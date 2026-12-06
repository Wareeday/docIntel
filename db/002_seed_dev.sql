-- Demo tenants (fixed ids so the dev-token endpoint can mint tokens for them).
insert into tenants (id, name) values
  ('11111111-1111-1111-1111-111111111111', 'Acme Health'),
  ('22222222-2222-2222-2222-222222222222', 'Beta Mutual Insurance')
on conflict do nothing;
