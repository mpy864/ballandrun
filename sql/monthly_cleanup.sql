-- Monthly clean-up: keeps the database under the Supabase Free plan limit (500 MB).
-- Run by .github/workflows/monthly_cleanup.yml. Full history lives in the Excel archive.
--
-- Rules (agreed Nov 2026):
--   Senior rankings (singles, doubles): last 18 months for all players + full history of Indian players
--   Youth rankings (singles, doubles):  last 18 months, Top 200 in each age category + full history of Indians
--   Tennis tables: kept empty (tennis lives in the Excel archive)
--
-- Before trimming, the ranks used for India's upsets are frozen, so old matches keep their
-- "upset given / taken" after the rankings behind them are deleted.

\set ON_ERROR_STOP on
set statement_timeout = 0;

-- 1. Freeze ranks for India matches (new matches since the last run)
refresh materialized view public.india_match_ranked_m;
insert into public.india_match_rank_frozen (kind, match_id, ind_rank, opp_rank)
select kind, match_id, ind_rank, opp_rank
  from public.india_match_ranked_m
 where ind_rank is not null and opp_rank is not null
on conflict (kind, match_id) do nothing;

-- 2. Trim rankings
begin;
delete from public.youth_rankings_singles
 where not (coalesce(publish_date >= current_date - interval '18 months' and age_cat_rank <= 200, false)
            or coalesce(country_code, '') = 'IND');

delete from public.youth_rankings_doubles
 where not (coalesce(publish_date >= current_date - interval '18 months' and age_cat_rank <= 200, false)
            or 'IND' in (coalesce(country_code1, ''), coalesce(country_code2, '')));

delete from public.rankings_singles_normalized r
 where r.ranking_date < current_date - interval '18 months'
   and not exists (select 1 from public.wtt_players p
                    where p.ittf_id = r.player_id and p.country_code = 'IND');

delete from public.rankings_doubles_teams r
 where r.publish_date < current_date - interval '18 months'
   and not exists (select 1 from public.wtt_players p
                    where p.ittf_id in (r.p1_ittf_id, r.p2_ittf_id) and p.country_code = 'IND');
commit;

-- 3. Give the space back
vacuum full public.youth_rankings_singles;
vacuum full public.youth_rankings_doubles;
vacuum full public.rankings_singles_normalized;
vacuum full public.rankings_doubles_teams;
