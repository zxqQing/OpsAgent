import asyncio
import logging
import os
import smtplib
import ssl
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate

from src.opsagent.repositories import notification_repository
from src.opsagent.schemas.schedule import NotificationOutbox
from src.opsagent.tools.redaction import redact


logger = logging.getLogger(__name__)
SCAN_INTERVAL_SECONDS = 5
SMTP_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    security: str
    sender: Address
    recipient: Address
    username: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "SmtpSettings | None":
        username = os.getenv("OPSAGENT_SMTP_USERNAME", "").strip()
        explicit_host = os.getenv("OPSAGENT_SMTP_HOST", "").strip()
        use_qq_defaults = not explicit_host and username.lower().endswith("@qq.com")
        host = "smtp.qq.com" if use_qq_defaults else explicit_host
        if not host:
            return None

        default_security = "ssl" if use_qq_defaults else "starttls"
        security = os.getenv("OPSAGENT_SMTP_SECURITY", default_security).strip().lower()
        if security not in {"starttls", "ssl"}:
            raise ValueError("OPSAGENT_SMTP_SECURITY 必须是 starttls 或 ssl")
        default_port = "465" if security == "ssl" else "587"
        try:
            port = int(os.getenv("OPSAGENT_SMTP_PORT", default_port))
        except ValueError:
            raise ValueError("OPSAGENT_SMTP_PORT 必须是有效端口号") from None
        if not 1 <= port <= 65535:
            raise ValueError("OPSAGENT_SMTP_PORT 必须是有效端口号")

        password = os.getenv("OPSAGENT_SMTP_PASSWORD", "")
        if bool(username) != bool(password):
            raise ValueError("请同时配置 OPSAGENT_SMTP_USERNAME 和 OPSAGENT_SMTP_PASSWORD")

        sender = _read_address("OPSAGENT_SMTP_FROM", default=username)
        recipient = _read_address("OPSAGENT_SMTP_TO")
        return cls(host, port, security, sender, recipient, username, password)


def _read_address(variable: str, *, default: str = "") -> Address:
    try:
        address = Address(addr_spec=os.getenv(variable, default).strip())
        if address.username and address.domain:
            return address
    except (MessageError, ValueError):
        pass
    raise ValueError(f"{variable} 必须填写一个有效的邮箱地址")


def _send_email(settings: SmtpSettings, notification: NotificationOutbox) -> None:
    payload = notification.payload
    result = payload["result"]
    project_name = payload.get("project_name") or "未知项目"
    subject_project = " ".join(project_name.split()) or "未知项目"
    message = EmailMessage()
    message["Subject"] = f"【OpsAgent 巡检异常】{subject_project}"
    message["From"] = settings.sender
    message["To"] = settings.recipient
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = f"<{notification.id}@{settings.sender.domain}>"
    body = [f"项目：{project_name}", f"巡检任务：{result['task']}", "", result["summary"]]
    if evidence := result.get("evidence"):
        body.extend(["", "关键证据", *(f"- {item}" for item in evidence)])
    message.set_content("\n".join(body))

    tls_context = ssl.create_default_context()
    if settings.security == "ssl":
        client = smtplib.SMTP_SSL(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS, context=tls_context)
    else:
        client = smtplib.SMTP(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS)

    try:
        if settings.security == "starttls":
            client.starttls(context=tls_context)
        if settings.username:
            client.login(settings.username, settings.password)
        refused = client.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    finally:
        # 断开连接失败时，保留发送阶段的结果。
        with suppress(OSError):
            client.quit()
        with suppress(OSError):
            client.close()


@asynccontextmanager
async def notification_lifespan():
    try:
        settings = SmtpSettings.from_env()
    except ValueError as exc:
        logger.error("邮件告警配置错误：%s", exc)
        settings = None
    if settings is None:
        yield
        return

    stop = asyncio.Event()
    task = asyncio.create_task(_run(settings, stop), name="notification-email")
    try:
        yield
    finally:
        stop.set()
        await task


async def _run(settings: SmtpSettings, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await asyncio.to_thread(_deliver_one, settings):
                continue
        except Exception:
            logger.exception("邮件通知队列处理失败，等待下次扫描")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=SCAN_INTERVAL_SECONDS)


def _deliver_one(settings: SmtpSettings) -> bool:
    notification = notification_repository.claim_due_notification()
    if notification is None:
        return False

    error = None
    try:
        _send_email(settings, notification)
    except Exception as exc:
        detail = str(exc)
        if settings.password:
            detail = detail.replace(settings.password, "[已脱敏]")
        error = f"{type(exc).__name__}: {redact(detail)}"[:2000]
        logger.warning("邮件通知发送失败，notification_id=%s，等待重试", notification.id)

    if not notification_repository.finish_delivery(notification, error=error):
        logger.warning("邮件通知的认领已失效，notification_id=%s", notification.id)
    return True
