"""
Historical NBA team-score backtest (non-betting).

This script evaluates a simple, chronological team-score forecast:
- Each team's recent points scored and allowed are calculated using only games
  completed before the game being predicted.
- A team's expected score blends its recent scoring average with its opponent's
  recent points-allowed average.
- A small home-court adjustment is applied to the score difference.

It does not use player props, odds, markets, or wager outcomes.

Run:
    python3 backtest_scores.py
    python3 backtest_scores.py --start 2025-10-21 --end 2026-04-12 --window 10

Outputs:
    backtest_results.csv
    A short metrics report in the terminal.
"""
import argparse
import csv
import json
import math
import time
from datetime import datetime, timezone
from collections import defaultdict, deque
from datetime import date, timedelta

import requests

SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NBAScoreBacktest/1.0)"}


def get_scoreboard(session, day):
    """Fetch completed NBA games for one calendar day."""
    response = session.get(
        SCOREBOARD_URL,
        params={"dates": day.strftime("%Y%m%d")},
        headers=HEADERS,
        timeout=25,
    )
    response.raise_for_status()
    return response.json()


def completed_games(payload, game_day):
    """Return normalized completed games from an ESPN scoreboard response."""
    games = []
    for event in payload.get("events", []):
        competitions = event.get("competitions") or []
        if not competitions:
            continue

        competition = competitions[0]
        status = (event.get("status") or {}).get("type") or {}
        if not status.get("completed"):
            continue

        teams = {}
        for item in competition.get("competitors", []):
            team = item.get("team") or {}
            side = item.get("homeAway")
            try:
                score = float(item.get("score"))
            except (TypeError, ValueError):
                continue
            abbreviation = team.get("abbreviation")
            if side in ("home", "away") and abbreviation:
                teams[side] = {"team": abbreviation, "score": score}

        if "home" not in teams or "away" not in teams:
            continue

        games.append({
            "date": game_day.isoformat(),
            "game_id": str(event.get("id", "")),
            "home_team": teams["home"]["team"],
            "away_team": teams["away"]["team"],
            "home_score": teams["home"]["score"],
            "away_score": teams["away"]["score"],
        })
    return games


def predict_score(team, opponent, history, league_average, window, is_home,
                  home_advantage):
    """
    Blend a team's recent scoring with its opponent's recent points allowed.
    Only entries already in history are available at prediction time.
    """
    team_games = list(history[team])[-window:]
    opp_games = list(history[opponent])[-window:]

    team_scoring = (
        sum(g["for"] for g in team_games) / len(team_games)
        if team_games else league_average
    )
    opponent_allowed = (
        sum(g["against"] for g in opp_games) / len(opp_games)
        if opp_games else league_average
    )

    forecast = 0.5 * team_scoring + 0.5 * opponent_allowed
    return forecast + (home_advantage / 2 if is_home else -home_advantage / 2)


def mean(values):
    return sum(values) / len(values) if values else float("nan")


def evaluate(rows):
    if not rows:
        return None

    home_errors = [r["pred_home"] - r["actual_home"] for r in rows]
    away_errors = [r["pred_away"] - r["actual_away"] for r in rows]
    all_errors = home_errors + away_errors
    game_margin_errors = [
        (r["pred_home"] - r["pred_away"])
        - (r["actual_home"] - r["actual_away"])
        for r in rows
    ]
    correct_winners = sum(
        (r["pred_home"] > r["pred_away"])
        == (r["actual_home"] > r["actual_away"])
        for r in rows
    )

    return {
        "games": len(rows),
        "team_score_mae": mean([abs(x) for x in all_errors]),
        "team_score_rmse": math.sqrt(mean([x * x for x in all_errors])),
        "home_score_mae": mean([abs(x) for x in home_errors]),
        "away_score_mae": mean([abs(x) for x in away_errors]),
        "margin_mae": mean([abs(x) for x in game_margin_errors]),
        "winner_accuracy": correct_winners / len(rows),
        "home_bias": mean(home_errors),
        "away_bias": mean(away_errors),
    }


def main():
    parser = argparse.ArgumentParser(description="Backtest NBA team score forecasts.")
    parser.add_argument("--start", default="2026-10-20",
                        help="First date to fetch, YYYY-MM-DD.")
    parser.add_argument("--end", default=date.today().isoformat(),
                        help="Last date to fetch, YYYY-MM-DD.")
    parser.add_argument("--window", type=int, default=10,
                        help="Number of recent games used per team.")
    parser.add_argument("--home-advantage", type=float, default=2.0,
                        help="Total home-court point adjustment.")
    parser.add_argument("--output", default="backtest_results.csv",
                        help="Output CSV path.")
    parser.add_argument("--output-json", default="backtest_results.json",
                        help="JSON output path for the website.")
    args = parser.parse_args()

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    if end < start:
        parser.error("--end must be on or after --start")
    if args.window < 1:
        parser.error("--window must be at least 1")

    session = requests.Session()
    history = defaultdict(lambda: deque(maxlen=max(args.window, 30)))
    league_points = []
    results = []
    day = start

    print(f"Fetching completed games from {start} through {end}...")
    while day <= end:
        try:
            payload = get_scoreboard(session, day)
            todays_games = completed_games(payload, day)
        except requests.RequestException as exc:
            print(f"Skipping {day}: request failed ({exc})")
            day += timedelta(days=1)
            continue

        # Predict every game before adding any results from this date.
        # This prevents a game from influencing another prediction that day.
        league_average = mean(league_points) if league_points else 112.0
        day_results = []
        for game in todays_games:
            home = game["home_team"]
            away = game["away_team"]
            pred_home = predict_score(
                home, away, history, league_average, args.window, True,
                args.home_advantage,
            )
            pred_away = predict_score(
                away, home, history, league_average, args.window, False,
                args.home_advantage,
            )
            day_results.append({
                **game,
                "pred_home": round(pred_home, 2),
                "pred_away": round(pred_away, 2),
                "actual_home": game["home_score"],
                "actual_away": game["away_score"],
                "home_score_error": round(pred_home - game["home_score"], 2),
                "away_score_error": round(pred_away - game["away_score"], 2),
            })

        results.extend(day_results)

        # Update team history only after all games on this date were predicted.
        for game in todays_games:
            history[game["home_team"]].append({
                "for": game["home_score"],
                "against": game["away_score"],
            })
            history[game["away_team"]].append({
                "for": game["away_score"],
                "against": game["home_score"],
            })
            league_points.extend([game["home_score"], game["away_score"]])

        if todays_games:
            print(f"  {day}: {len(todays_games)} completed game(s)")
        day += timedelta(days=1)
        time.sleep(0.12)

    if not results:
        raise SystemExit("No completed games were found. Check the date range or ESPN response.")

    columns = [
        "date", "game_id", "home_team", "away_team",
        "pred_home", "pred_away", "actual_home", "actual_away",
        "home_score_error", "away_score_error",
    ]
    with open(args.output, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)

    metrics = evaluate(results)
    with open(args.output_json, "w", encoding="utf-8") as file:
        json.dump({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "window": args.window,
            "metrics": metrics,
            "games": results,
        }, file, separators=(",", ":"))

    print("\nBacktest summary")
    print("----------------")
    print(f"Games evaluated:       {metrics['games']}")
    print(f"Team-score MAE:        {metrics['team_score_mae']:.2f} points")
    print(f"Team-score RMSE:       {metrics['team_score_rmse']:.2f} points")
    print(f"Home-score MAE:        {metrics['home_score_mae']:.2f} points")
    print(f"Away-score MAE:        {metrics['away_score_mae']:.2f} points")
    print(f"Score-margin MAE:      {metrics['margin_mae']:.2f} points")
    print(f"Winner accuracy:       {metrics['winner_accuracy']:.1%}")
    print(f"Average home error:    {metrics['home_bias']:+.2f} points")
    print(f"Average away error:    {metrics['away_bias']:+.2f} points")
    print(f"Saved game predictions to {args.output} and {args.output_json}")
    print("\nNote: this is a simple baseline, not the website simulator's output.")


if __name__ == "__main__":
    main()
