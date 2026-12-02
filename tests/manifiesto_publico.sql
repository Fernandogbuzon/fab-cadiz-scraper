-- Ejecutar con psql en una base PostgreSQL de pruebas vacía. Todo se revierte al final.
\set ON_ERROR_STOP on
begin;
create role anon;
create role authenticated;
create role service_role;
create table public.clubs (id uuid primary key, slug text, nota_interna text);
create table public.club_team_aliases (id uuid primary key, club_id uuid, team_name text, is_primary boolean, priority int);
create table public.competitions (id uuid primary key, name text, season text);
create table public.comp_categories (id uuid primary key, competition_id uuid, name text);
create table public.comp_groups (id uuid primary key, category_id uuid, name text, phase text);
create table public.matches (id uuid primary key, group_id uuid, jornada text, fecha text, hora text,
  local text, visitante text, marcador_local int, marcador_visitante int, pabellon text, es_resultado boolean, estado text);
create table public.standings (id uuid primary key, group_id uuid, equipo text, posicion int, partidos_jugados int,
  partidos_ganados int, partidos_perdidos int, puntos_favor int, puntos_contra int, diferencia int, puntos int);
grant select on all tables in schema public to service_role;
\ir ../sql/007_fab_manifiesto_publico.sql

do $$
declare
  g1 constant uuid := '00000000-0000-0000-0000-000000000001';
  g2 constant uuid := '00000000-0000-0000-0000-000000000002';
  vacio text := md5('');
  anterior jsonb;
  actual jsonb;
begin
  assert not has_function_privilege('anon', 'public.fab_manifiesto_publico()', 'EXECUTE');
  assert not has_function_privilege('authenticated', 'public.fab_manifiesto_publico()', 'EXECUTE');
  assert has_function_privilege('service_role', 'public.fab_manifiesto_publico()', 'EXECUTE');
  assert not (select prosecdef from pg_proc where oid = 'public.fab_manifiesto_publico()'::regprocedure);
  actual := public.fab_manifiesto_publico();
  assert actual = jsonb_build_object('version', 1, 'grupos', '{}'::jsonb, 'dimensiones',
    jsonb_build_object('clubs', vacio, 'club_team_aliases', vacio, 'competitions', vacio, 'comp_categories', vacio, 'comp_groups', vacio));

  insert into public.clubs values(g1, 'adesa', 'privado');
  insert into public.comp_groups(id, name) values(g1, 'A'), (g2, 'B');
  insert into public.matches(id, group_id, local, marcador_local) values(g1,g1,'Local',52), (g2,g1,'Otro',43);
  anterior := public.fab_manifiesto_publico();
  assert anterior->'grupos'->>g1::text ~ '^[0-9a-f]{32}$' and anterior->'grupos'->>g2::text = vacio;
  -- Cambia el orden físico y un dato privado. Las proyecciones públicas son idénticas.
  update public.matches set local = local where id = g1;
  update public.clubs set nota_interna = 'modificado' where id = g1;
  assert public.fab_manifiesto_publico() = anterior;
  update public.matches set marcador_local = 53 where id = g1;
  actual := public.fab_manifiesto_publico();
  assert actual->'dimensiones' = anterior->'dimensiones';
  assert actual->'grupos'->g1::text <> anterior->'grupos'->g1::text and actual->'grupos'->>g2::text = vacio;
  anterior := actual;
  insert into public.standings(id,group_id,equipo,puntos) values(g1,g1,'Local',2);
  actual := public.fab_manifiesto_publico();
  assert actual->'grupos'->g1::text <> anterior->'grupos'->g1::text;
  update public.standings set puntos=3 where id=g1;
  assert public.fab_manifiesto_publico() <> actual;
  delete from public.standings where id=g1;
  assert public.fab_manifiesto_publico() = anterior;
  update public.matches set group_id = g2 where id=g1;
  actual := public.fab_manifiesto_publico();
  assert actual->'grupos'->g1::text <> anterior->'grupos'->g1::text and actual->'grupos'->>g2::text <> vacio;
  delete from public.matches where group_id = g2;
  assert public.fab_manifiesto_publico()->'grupos'->>g2::text = vacio;
  delete from public.comp_groups where id = g2;
  assert not (public.fab_manifiesto_publico()->'grupos' ? g2::text);
  update public.clubs set slug='adesa-80' where id=g1;
  assert public.fab_manifiesto_publico()->'dimensiones'->'clubs' <> anterior->'dimensiones'->'clubs';
end $$;
set local role service_role;
select public.fab_manifiesto_publico();
rollback;
