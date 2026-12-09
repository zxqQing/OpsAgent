EXPLORATION_USER_PROMPT = """
# 项目基本信息

{project_info}

# 主机环境信息

{host_info}

# 可用工具

{available_tools}

# 当前探查任务

{task}

只使用本次提供的工具。先确认对象与当前项目有关，复用已取得的观测。文件路径相对于工具绑定的根目录。
返回符合指定结构的 JSON。没有证据或没有可用工具时记录缺口。
"""
