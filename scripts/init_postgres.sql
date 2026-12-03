\getenv app_password POSTGRES_PASSWORD
CREATE ROLE melnitsa LOGIN PASSWORD :'app_password';
CREATE SCHEMA melnitsa AUTHORIZATION melnitsa;
ALTER ROLE postgres PASSWORD NULL;
