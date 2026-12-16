-- Initialize pgvector extension in CartRemedy formal database and create isolated Medusa database.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE DATABASE cartremedy_medusa OWNER cartremedy;
