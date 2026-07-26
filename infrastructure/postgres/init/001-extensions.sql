-- Enable required extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- Create separate databases for Keycloak and OpenFGA
-- (Postgres init scripts run in the default POSTGRES_DB database)
-- Keycloak and OpenFGA manage their own schemas
