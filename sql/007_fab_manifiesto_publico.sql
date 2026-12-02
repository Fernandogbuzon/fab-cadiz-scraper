-- CENTRAL. Mantener estas proyecciones alineadas con COLUMNAS de sincronizar-respaldo.ts en CLUB.
create or replace function public.fab_manifiesto_publico()
returns jsonb language sql stable security invoker set search_path = '' as $$
  with filas_dimension(tabla, id, valores) as (
    select 'clubs', id, jsonb_build_array(id, slug)
      from public.clubs
    union all
    select 'club_team_aliases', id, jsonb_build_array(id, club_id, team_name, is_primary, priority)
      from public.club_team_aliases
    union all
    select 'competitions', id, jsonb_build_array(id, name, season)
      from public.competitions
    union all
    select 'comp_categories', id, jsonb_build_array(id, competition_id, name)
      from public.comp_categories
    union all
    select 'comp_groups', id, jsonb_build_array(id, category_id, name, phase)
      from public.comp_groups
  ), huellas_dimension as (
    select tabla, md5(string_agg(md5(valores::text), '' order by id)) as huella
      from filas_dimension group by tabla
  ), filas_grupo as (
    select group_id, 'm'::text as tipo, id, jsonb_build_array(
      id, group_id, jornada, fecha, hora, local, visitante, marcador_local, marcador_visitante,
      pabellon, es_resultado, estado
    ) as valores from public.matches
    union all
    select group_id, 's', id, jsonb_build_array(
      id, group_id, equipo, posicion, partidos_jugados, partidos_ganados, partidos_perdidos,
      puntos_favor, puntos_contra, diferencia, puntos
    ) from public.standings
  ), huellas_grupo as (
    -- Cada tabla se recorre una vez. Tipo y UUID fijan el orden aunque se muevan las filas.
    select group_id, md5(string_agg(tipo || md5(valores::text), '' order by tipo collate "C", id)) as huella
      from filas_grupo group by group_id
  )
  select jsonb_build_object(
    'version', 1,
    'dimensiones', (select jsonb_object_agg(d.tabla, coalesce(h.huella, md5('')))
      from unnest(array['clubs','club_team_aliases','competitions','comp_categories','comp_groups']) as d(tabla)
      left join huellas_dimension h using (tabla)),
    'grupos', (select coalesce(jsonb_object_agg(g.id, coalesce(h.huella, md5(''))), '{}'::jsonb)
      from public.comp_groups g left join huellas_grupo h on h.group_id = g.id)
  );
$$;

revoke all on function public.fab_manifiesto_publico() from public, anon, authenticated;
grant execute on function public.fab_manifiesto_publico() to service_role;
notify pgrst, 'reload schema';
