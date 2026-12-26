CREATE TABLE memory (
    id CHAR(36) NOT NULL,
    project_id VARCHAR(36) NULL COMMENT '项目排查经验所属项目',
    type VARCHAR(24) COLLATE utf8mb4_bin NOT NULL COMMENT 'troubleshooting 项目排查经验，tool 跨项目工具经验，preference 跨项目用户偏好',
    title VARCHAR(200) NOT NULL,
    summary TEXT NOT NULL COMMENT '检索结果展示用的摘要',
    trigger_condition TEXT NULL COMMENT '适用场景或触发条件',
    content MEDIUMTEXT NOT NULL COMMENT 'Markdown 正文',
    session_id VARCHAR(128) COLLATE utf8mb4_bin NULL COMMENT '来源会话 ID',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    CONSTRAINT ck_memory_scope CHECK (
        (type = 'troubleshooting' AND project_id IS NOT NULL) OR
        (type IN ('tool', 'preference') AND project_id IS NULL)
    ),
    KEY ix_memory_project_type_updated (project_id, type, updated_at),
    KEY ix_memory_type_updated (type, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='长期记忆';
