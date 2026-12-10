CREATE TABLE clubs (
  id TEXT PRIMARY KEY NOT NULL, slug TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE club_team_aliases (
  id TEXT PRIMARY KEY NOT NULL, club_id TEXT NOT NULL REFERENCES clubs(id),
  team_name TEXT NOT NULL, is_primary INTEGER CHECK(is_primary IN (0, 1)), priority INTEGER
) STRICT;
CREATE TABLE competitions (
  id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, season TEXT
) STRICT;
CREATE TABLE comp_categories (
  id TEXT PRIMARY KEY NOT NULL, competition_id TEXT NOT NULL REFERENCES competitions(id), name TEXT NOT NULL
) STRICT;
CREATE TABLE comp_groups (
  id TEXT PRIMARY KEY NOT NULL, category_id TEXT NOT NULL REFERENCES comp_categories(id), name TEXT NOT NULL, phase TEXT
) STRICT;
CREATE TABLE matches (
  id TEXT PRIMARY KEY NOT NULL, group_id TEXT NOT NULL REFERENCES comp_groups(id), jornada TEXT, fecha TEXT,
  hora TEXT, local TEXT NOT NULL, visitante TEXT NOT NULL, marcador_local INTEGER, marcador_visitante INTEGER,
  pabellon TEXT, es_resultado INTEGER CHECK(es_resultado IN (0, 1)), estado TEXT, match_key TEXT UNIQUE
) STRICT;
CREATE TABLE standings (
  id TEXT PRIMARY KEY NOT NULL, group_id TEXT NOT NULL REFERENCES comp_groups(id), equipo TEXT NOT NULL,
  posicion INTEGER, partidos_jugados INTEGER, partidos_ganados INTEGER, partidos_perdidos INTEGER,
  puntos_favor INTEGER, puntos_contra INTEGER, diferencia INTEGER, puntos INTEGER, UNIQUE(group_id, equipo)
) STRICT;
CREATE INDEX club_team_aliases_club ON club_team_aliases(club_id);
CREATE INDEX competitions_season ON competitions(season);
CREATE INDEX comp_categories_competition ON comp_categories(competition_id);
CREATE INDEX comp_groups_category ON comp_groups(category_id);
CREATE INDEX matches_group ON matches(group_id);
CREATE INDEX standings_group_posicion ON standings(group_id, posicion);
