-- Create databases for services that need their own
-- (Postgres init scripts run as superuser in POSTGRES_DB)

CREATE DATABASE keycloak OWNER ragadmin;
CREATE DATABASE openfga OWNER ragadmin;
CREATE DATABASE outline OWNER ragadmin;

-- Grant permissions
GRANT ALL PRIVILEGES ON DATABASE keycloak TO ragadmin;
GRANT ALL PRIVILEGES ON DATABASE openfga TO ragadmin;
GRANT ALL PRIVILEGES ON DATABASE outline TO ragadmin;
