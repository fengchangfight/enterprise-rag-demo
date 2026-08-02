-- Enable required extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- Create a separate database for Keycloak
-- (Postgres init scripts run in the default POSTGRES_DB database)
-- Keycloak manages its own schema
