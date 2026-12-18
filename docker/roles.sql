\getenv migrator_password MIGRATOR_PASSWORD
\getenv app_password APP_PASSWORD
\getenv monitor_password MONITOR_PASSWORD
CREATE ROLE wcrs_migrator LOGIN PASSWORD :'migrator_password';
CREATE ROLE wcrs_app LOGIN PASSWORD :'app_password';
CREATE ROLE wcrs_monitor LOGIN PASSWORD :'monitor_password';
GRANT CREATE ON DATABASE wcrs TO wcrs_migrator;
GRANT CREATE ON SCHEMA public TO wcrs_migrator;
