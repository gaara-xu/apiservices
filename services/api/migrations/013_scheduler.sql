-- 保留已迁移的任务，增加排序、日志开关、最后触发秒和执行日志
CREATE TABLE IF NOT EXISTS t_task (
 id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, taskName VARCHAR(255), corn VARCHAR(255),
 url VARCHAR(255), remake VARCHAR(255), status VARCHAR(255), taskType VARCHAR(255), resp VARCHAR(255)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
SET @scheduler_ddl = IF(EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='t_task' AND column_name='sortOrder'), 'SELECT 1', 'ALTER TABLE t_task ADD COLUMN sortOrder BIGINT NOT NULL DEFAULT 0');
PREPARE scheduler_migration FROM @scheduler_ddl;
EXECUTE scheduler_migration;
DEALLOCATE PREPARE scheduler_migration;
SET @scheduler_ddl = IF(EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='t_task' AND column_name='enableLog'), 'SELECT 1', 'ALTER TABLE t_task ADD COLUMN enableLog TINYINT NOT NULL DEFAULT 0');
PREPARE scheduler_migration FROM @scheduler_ddl;
EXECUTE scheduler_migration;
DEALLOCATE PREPARE scheduler_migration;
SET @scheduler_ddl = IF(EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='t_task' AND column_name='schedulerSlot'), 'SELECT 1', 'ALTER TABLE t_task ADD COLUMN schedulerSlot BIGINT NULL');
PREPARE scheduler_migration FROM @scheduler_ddl;
EXECUTE scheduler_migration;
DEALLOCATE PREPARE scheduler_migration;
CREATE TABLE IF NOT EXISTS tasklog  (
		  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '日志主键',
		  taskId BIGINT UNSIGNED NOT NULL COMMENT '任务ID',
		  taskName VARCHAR(255) DEFAULT '' COMMENT '任务名称',
		  corn VARCHAR(255) DEFAULT '' COMMENT '定时表达式',
		  url VARCHAR(500) DEFAULT '' COMMENT '请求URL',
		  taskType VARCHAR(20) DEFAULT '' COMMENT '请求方式',
		  triggerType VARCHAR(20) DEFAULT '' COMMENT '触发类型 cron/manual',
		  startedAt DATETIME NOT NULL COMMENT '开始时间',
		  finishedAt DATETIME NOT NULL COMMENT '结束时间',
		  costMs BIGINT NOT NULL DEFAULT 0 COMMENT '耗时毫秒',
		  success TINYINT NOT NULL DEFAULT 0 COMMENT '是否成功 1成功 0失败',
		  statusCode INT NOT NULL DEFAULT 0 COMMENT 'HTTP状态码',
		  respSample VARCHAR(500) DEFAULT '' COMMENT '响应截断',
		  errorMsg VARCHAR(500) DEFAULT '' COMMENT '错误信息',
		  createdAt DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
		  PRIMARY KEY (id),
		  KEY idx_taskid_created (taskId, createdAt),
		  KEY idx_created (createdAt)
		) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='定时任务执行日志表';
