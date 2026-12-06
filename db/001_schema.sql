-- DocIntel schema: multi-tenant, Row-Level-Security enforced at the database.
-- Works on plain Postgres+pgvector (docker) and on Supabase (SQL editor).

create extension if not exists vector;
create extension if not exists pgcrypto;

-- Per-request tenant context, set by the API with set_config(..., true) inside each transaction.
create or replace function app_tenant() returns uuid language sql stable as
$$ select nullif(current_setting('app.tenant_id', true), '')::uuid $$;

create or replace function app_role() returns text language sql stable as
$$ select coalesce(nullif(current_setting('app.user_role', true), ''), 'none') $$;

create table tenants (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  created_at timestamptz not null default now()
);

create table documents (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  filename text not null,
  doc_type text not null,
  sha256 text not null,
  storage_path text not null,
  page_count int not null default 0,
  page_dims jsonb not null default '[]',          -- page height/width ratio per page
  status text not null default 'queued'
    check (status in ('queued','ocr','embedding','extracting','done','needs_review','failed')),
  error text,
  uploaded_by text not null,
  created_at timestamptz not null default now(),
  unique (tenant_id, sha256)
);

-- One row per physical line of text. This is what citations point to.
create table doc_lines (
  id bigint generated always as identity primary key,
  tenant_id uuid not null references tenants(id) on delete cascade,
  document_id uuid not null references documents(id) on delete cascade,
  page int not null,
  line_no int not null,
  text text not null,
  conf real not null default 1,                    -- OCR confidence 0..1 (native text = 1)
  source text not null check (source in ('native','ocr')),
  bbox real[] not null,                            -- normalised [x0,y0,x1,y1], origin top-left
  unique (document_id, page, line_no)
);
create index doc_lines_lookup on doc_lines (tenant_id, document_id, page);

create table chunks (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  document_id uuid not null references documents(id) on delete cascade,
  page int not null,
  line_start int not null,
  line_end int not null,
  text text not null,
  tsv tsvector generated always as (to_tsvector('english', text)) stored,
  embedding vector(384) not null                   -- BAAI/bge-small-en-v1.5
);
create index chunks_embedding_idx on chunks using hnsw (embedding vector_cosine_ops);
create index chunks_tsv_idx on chunks using gin (tsv);
create index chunks_doc_idx on chunks (tenant_id, document_id);

create table extractions (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  document_id uuid not null unique references documents(id) on delete cascade,
  doc_type text not null,
  data jsonb not null,                             -- validated Pydantic output
  fields jsonb not null,                           -- per-field value, confidence, citation
  confidence real not null,
  status text not null check (status in ('auto_approved','needs_review','reviewed')),
  model text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table review_items (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  kind text not null check (kind in ('extraction_field','rag_answer','pipeline_error')),
  document_id uuid references documents(id) on delete cascade,
  extraction_id uuid references extractions(id) on delete cascade,
  field_path text,
  reason text not null,
  proposed jsonb,                                  -- {"value": ...}
  confidence real,
  evidence jsonb,                                  -- citation / question+answer
  status text not null default 'open' check (status in ('open','approved','corrected','rejected')),
  resolution jsonb,
  resolved_by text,
  resolved_at timestamptz,
  created_at timestamptz not null default now()
);
create index review_open_idx on review_items (tenant_id, status, created_at desc);

-- Append-only, hash-chained audit trail (tamper evident).
create table audit_log (
  id bigint generated always as identity primary key,
  tenant_id uuid not null references tenants(id) on delete cascade,
  actor text not null,
  action text not null,
  entity text not null,
  entity_id text,
  detail jsonb not null default '{}',
  created_at timestamptz not null,
  prev_hash text not null,
  hash text not null
);

-- ---------------------------------------------------------------- RLS
do $$
declare t text;
begin
  foreach t in array array['tenants','documents','doc_lines','chunks','extractions','review_items','audit_log'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
  end loop;

  create policy tenants_sel on tenants for select using (id = app_tenant());

  foreach t in array array['documents','doc_lines','chunks','extractions','review_items','audit_log'] loop
    execute format('create policy %I on %I for select using (tenant_id = app_tenant())', t||'_sel', t);
    execute format('create policy %I on %I for insert with check (tenant_id = app_tenant())', t||'_ins', t);
  end loop;

  foreach t in array array['doc_lines','chunks','extractions'] loop
    execute format('create policy %I on %I for update using (tenant_id = app_tenant()) with check (tenant_id = app_tenant())', t||'_upd', t);
    execute format('create policy %I on %I for delete using (tenant_id = app_tenant())', t||'_del', t);
  end loop;
end $$;

-- documents: anyone in the tenant may update status; only admins may delete.
create policy documents_upd on documents for update
  using (tenant_id = app_tenant()) with check (tenant_id = app_tenant());
create policy documents_del on documents for delete
  using (tenant_id = app_tenant() and app_role() = 'admin');

-- review_items: decisions only by reviewers/admins (enforced in the DB, not just the API).
create policy review_items_upd on review_items for update
  using (tenant_id = app_tenant() and app_role() in ('reviewer','admin'))
  with check (tenant_id = app_tenant() and app_role() in ('reviewer','admin'));
create policy review_items_del on review_items for delete
  using (tenant_id = app_tenant() and app_role() = 'admin');

-- ---------------------------------------------------------------- application role
-- The API connects as app_user, which can NOT bypass RLS. Change this password!
do $$ begin
  if not exists (select from pg_roles where rolname = 'app_user') then
    create role app_user login password 'app_user_pw' nosuperuser nobypassrls;
  end if;
end $$;

alter role app_user set search_path = public, extensions;   -- 'extensions' = Supabase's pgvector schema
grant usage on schema public to app_user;
grant select, insert, update, delete on all tables in schema public to app_user;
revoke update, delete on audit_log from app_user;            -- append-only
revoke insert, update, delete on tenants from app_user;
grant usage, select on all sequences in schema public to app_user;
