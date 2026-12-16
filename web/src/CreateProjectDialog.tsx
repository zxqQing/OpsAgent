import { Button, Form, Input, InputNumber, Modal, Segmented, Select, Switch } from 'antd';
import { ChevronDown } from 'lucide-react';
import { useRef, useState } from 'react';
import { createProject, type ArchiveProject, type CreateProjectRequest } from './projects';

type Fields = {
  name: string;
  environment: 'LOCAL' | 'SSH';
  projectPath?: string;
  host: string;
  port: number;
  username: string;
  auth: 'PASSWORD' | 'KEY';
  keyMode: 'content' | 'path';
  password: string;
  privateKey: string;
  privateKeyPath: string;
  localEnabled: boolean;
  localPath: string;
  localSubdir?: string;
  gitEnabled: boolean;
  gitUrl: string;
  gitRef?: string;
  gitSubdir?: string;
  gitToken?: string;
};

const initialValues = {
  environment: 'LOCAL', port: 22, auth: 'PASSWORD', keyMode: 'content', localEnabled: false, gitEnabled: false,
};
const requiredText = (message: string) => [{ required: true, whitespace: true, message }];
const optional = (value?: string) => value?.trim() || undefined;

function createRequest(fields: Fields): CreateProjectRequest {
  const request: CreateProjectRequest = {
    name: fields.name.trim(), environment_type: fields.environment, project_path: optional(fields.projectPath),
  };
  if (fields.environment === 'SSH') {
    const host = { host: fields.host.trim(), port: fields.port, username: fields.username.trim() };
    if (fields.auth === 'PASSWORD') request.connection = { ...host, auth_type: 'PASSWORD', password: fields.password };
    else if (fields.keyMode === 'path') {
      request.connection = { ...host, auth_type: 'KEY', private_key_path: fields.privateKeyPath.trim() };
    } else request.connection = { ...host, auth_type: 'KEY', private_key: fields.privateKey };
  }
  if (fields.localEnabled || fields.gitEnabled) {
    request.source_config = {
      local: fields.localEnabled ? { local_path: fields.localPath.trim(), subdir: optional(fields.localSubdir) } : undefined,
      git: fields.gitEnabled ? {
        git_url: fields.gitUrl.trim(), ref: optional(fields.gitRef), subdir: optional(fields.gitSubdir),
        git_token: optional(fields.gitToken),
      } : undefined,
    };
  }
  return request;
}

export default function CreateProjectDialog({ onClose, onCreated }: {
  onClose: () => void;
  onCreated: (project: ArchiveProject) => void;
}) {
  const [form] = Form.useForm<Fields>();
  const environment = Form.useWatch('environment', form) ?? 'LOCAL';
  const auth = Form.useWatch('auth', { form, preserve: true }) ?? 'PASSWORD';
  const keyMode = Form.useWatch('keyMode', { form, preserve: true }) ?? 'content';
  const localEnabled = Form.useWatch('localEnabled', form);
  const gitEnabled = Form.useWatch('gitEnabled', form);
  const posting = useRef(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function submit(fields: Fields) {
    if (posting.current) return;
    posting.current = true;
    setLoading(true);
    setError('');
    try {
      const project = await createProject(createRequest(fields));
      onCreated(project);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '创建项目失败，请重试。');
    } finally {
      posting.current = false;
      setLoading(false);
    }
  }

  return <Modal open centered title="创建项目" onCancel={onClose} width={920} footer={null}
    className="create-project-dialog" closable={!loading} keyboard={!loading} maskClosable={false}
    styles={{ mask: { backgroundColor: 'rgba(65, 50, 99, .33)' } }}>
    <Form form={form} layout="vertical" initialValues={initialValues} onFinish={submit} scrollToFirstError>
      <fieldset className="create-project-section">
        <legend>基本信息</legend>
        <div className="create-project-pair">
          <Form.Item label="项目名称" name="name" rules={requiredText('请输入项目名称')}>
            <Input maxLength={100} placeholder="例如 订单服务" autoFocus />
          </Form.Item>
          <Form.Item label="运行环境" name="environment" required>
            <Segmented block options={[{ label: '本地', value: 'LOCAL' }, { label: 'SSH', value: 'SSH' }]} />
          </Form.Item>
        </div>
        <Form.Item label={environment === 'LOCAL' ? '部署路径' : '部署路径（选填）'} name="projectPath"
          rules={environment === 'LOCAL' ? requiredText('请输入部署路径') : []}>
          <Input maxLength={1024} placeholder="填写项目在运行环境中的目录" />
        </Form.Item>
      </fieldset>

      {environment === 'SSH' && <fieldset className="create-project-section">
        <legend>SSH 连接</legend>
        <div className="create-project-host">
          <Form.Item label="主机" name="host" rules={requiredText('请输入主机地址')}><Input /></Form.Item>
          <Form.Item label="端口" name="port" rules={[{ type: 'integer', required: true, min: 1, max: 65535, message: '请输入 1–65535 的整数' }]}>
            <InputNumber min={1} max={65535} controls={false} />
          </Form.Item>
          <Form.Item label="用户名" name="username" rules={requiredText('请输入 SSH 用户名')}><Input /></Form.Item>
        </div>
        <div className="create-project-pair">
          <Form.Item label="认证方式" name="auth" required>
            <Select options={[{ label: '密码', value: 'PASSWORD' }, { label: '密钥', value: 'KEY' }]} />
          </Form.Item>
          {auth === 'PASSWORD' ? <Form.Item label="登录密码" name="password" rules={[{ required: true, message: '请输入登录密码' }]}>
            <Input.Password placeholder="请输入密码" autoComplete="new-password" />
          </Form.Item> : <Form.Item label="密钥来源" name="keyMode" required>
            <Select options={[{ label: '私钥内容', value: 'content' }, { label: 'OpsAgent 主机上的私钥路径', value: 'path' }]} />
          </Form.Item>}
        </div>
        {auth === 'KEY' && (keyMode === 'path'
          ? <Form.Item label="私钥路径" name="privateKeyPath" rules={requiredText('请输入私钥路径')}>
            <Input maxLength={1024} autoComplete="off" />
          </Form.Item> : <Form.Item label="私钥内容" name="privateKey" rules={requiredText('请输入私钥内容')}>
            <Input.TextArea rows={3} autoComplete="off" spellCheck={false} />
          </Form.Item>)}
      </fieldset>}

      <fieldset className="create-project-section">
        <legend>源码配置 <span>（选填）</span></legend>
        <p className="create-project-hint">可同时配置本地目录和 Git 仓库。</p>
        <div className="create-project-pair">
          <section className="create-source-card" aria-labelledby="create-local-title">
            <header><h3 id="create-local-title">本地源码</h3>
              <Form.Item name="localEnabled" valuePropName="checked" noStyle>
                <Switch aria-labelledby="create-local-title" />
              </Form.Item>
            </header>
            {localEnabled && <div className="create-source-fields">
              <Form.Item label="本地源码路径" name="localPath" extra="OpsAgent 主机上的绝对路径。"
                rules={requiredText('请输入本地源码路径')}>
                <Input maxLength={1024} placeholder="例如 /opt/opsagent/sources/orders" />
              </Form.Item>
              <Form.Item label="源码子目录（选填）" name="localSubdir"><Input maxLength={1024} placeholder="例如 services/orders" /></Form.Item>
            </div>}
          </section>
          <section className="create-source-card" aria-labelledby="create-git-title">
            <header><h3 id="create-git-title">Git 仓库</h3>
              <Form.Item name="gitEnabled" valuePropName="checked" noStyle>
                <Switch aria-labelledby="create-git-title" />
              </Form.Item>
            </header>
            {gitEnabled && <div className="create-source-fields">
              <Form.Item label="仓库地址" name="gitUrl" rules={requiredText('请输入仓库地址')}>
                <Input maxLength={2048} placeholder="https://github.com/example/orders" />
              </Form.Item>
              <Form.Item label="分支 / 标签 / 提交（选填）" name="gitRef"><Input maxLength={255} placeholder="使用仓库默认分支" /></Form.Item>
              <details className="create-project-advanced">
                <summary><ChevronDown size={16} />高级选项</summary>
                <Form.Item label="源码子目录（选填）" name="gitSubdir"><Input maxLength={1024} /></Form.Item>
                <Form.Item label="GitHub Token（选填）" name="gitToken" extra="仅用于 HTTPS GitHub 仓库。">
                  <Input.Password maxLength={512} autoComplete="new-password" />
                </Form.Item>
              </details>
            </div>}
          </section>
        </div>
      </fieldset>
      {error && <p className="create-project-error" role="alert">{error}</p>}
      <footer className="create-project-footer">
        <p>创建后将自动发现项目并生成档案。</p>
        <div><Button disabled={loading} onClick={onClose}>取消</Button>
          <Button type="primary" htmlType="submit" loading={loading}>创建项目</Button></div>
      </footer>
    </Form>
  </Modal>;
}
