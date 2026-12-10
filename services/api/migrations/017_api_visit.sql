-- 按北京时间每日统计匹配业务路由的 HTTP 接口访问次数
CREATE TABLE IF NOT EXISTS api_visit (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  stat_date DATE NOT NULL,
  method VARCHAR(16) NOT NULL,
  path VARCHAR(255) NOT NULL,
  count BIGINT UNSIGNED NOT NULL DEFAULT 0,
  UNIQUE KEY uk_date_method_path (stat_date, method, path),
  INDEX idx_date (stat_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
