"""
Forecast lesson, step 2b: seasonality by FESTIVAL DATE instead of calendar month.

    python -m kkj.study.learn.step2b_festivals

Why: Dhanteras moves between October and November (10 Nov 2023, 29 Oct 2024, 18 Oct 2025, 6 Nov 2026), so a
calendar-month index puts the Diwali peak in the wrong month in some years.

How (all from daily sales, using only days up to the forecast month):
  1. Festival windows, sized from D TOPS daily sales around each festival (step 2b notes in the reply):
       Diwali season  = Dhanteras - 21 days .. Dhanteras + 1   (1.5-2x for 3 weeks, ~11x on Dhanteras)
       Akshaya Tritiya = day before .. the day                  (~4x, ~7x)
       Dussehra, Gudi Padwa = the day                           (~3x)
     Dates come from config.festival in the database (checked against sales up to 2025, 2026-27 entered).
  2. Normal rate = pieces per day on NON-festival days over the last 12 months.
  3. Festival lift = each past festival window's pieces / the normal rate of the 12 months before it, averaged
     over past years -> "the Diwali season is worth N normal days".
  4. Forecast for a month = normal days in the month x normal rate (x month index, in the 2nd variant)
                           + for each festival window touching the month: lift x normal rate x share of the window
                             falling in that month.
Uses the same data, tests and scoring as step 2 (kkj.study.learn.step2_forecast).
"""
import numpy as np
import pandas as pd

from kkj.study.learn import step2_forecast as s2

WINDOWS = {"Dhanteras": (-21, 1), "Akshaya Tritiya": (-1, 0), "Dussehra": (0, 0), "Gudi Padwa": (0, 0)}
DAY = pd.Timedelta(days=1)


def festival_dates():
    from kkj import settings
    with settings.app_engine().connect() as conn:
        f = pd.read_sql("SELECT name, day FROM config.festival", conn)
    f["day"] = pd.to_datetime(f["day"])
    return f[f["name"].isin(WINDOWS)]


def build_events(fest):
    """One row per festival per year: name, first and last day of its window. Where windows overlap (Dussehra
    often falls inside the Diwali season) the day belongs to the Diwali season only."""
    ev = []
    for name, day in fest.sort_values("day").itertuples(index=False):
        lo, hi = WINDOWS[name]
        ev.append({"name": name, "start": day + lo * DAY, "end": day + hi * DAY})
    ev = pd.DataFrame(ev)
    diwali = ev[ev["name"] == "Dhanteras"]
    inside = ev.apply(lambda r: r["name"] != "Dhanteras" and
                      ((diwali["start"] <= r["start"]) & (diwali["end"] >= r["end"])).any(), axis=1)
    return ev[~inside].reset_index(drop=True)


class FestivalModel:
    def __init__(self, daily, events):
        self.daily = daily                              # pieces per calendar day, every day (0 when none sold)
        self.events = events
        is_fest = pd.Series(False, index=daily.index)
        for e in events.itertuples():
            is_fest[e.start:e.end] = True
        self.is_fest = is_fest

    def normal_rate(self, end, days=365):
        """Pieces per normal (non-festival) day over the `days` up to `end`."""
        sl = slice(end - (days - 1) * DAY, end)
        normal = ~self.is_fest[sl]
        return self.daily[sl][normal].sum() / max(normal.sum(), 1)

    def lifts(self, end):
        """Per festival: average of (window pieces / normal rate before it) over windows finished by `end`."""
        out = {}
        first = self.daily.index[0] + 365 * DAY        # need a year of normal days before a window to measure it
        for name, g in self.events.groupby("name"):
            ratios = [self.daily[e.start:e.end].sum() / self.normal_rate(e.start - DAY)
                      for e in g.itertuples() if e.end <= end and e.start >= first]
            ratios = [r for r in ratios if np.isfinite(r)]
            out[name] = np.mean(ratios) if ratios else None
        return out

    def month_index(self, end):
        """Normal-day rate per calendar month / overall normal-day rate, from all history up to `end`."""
        d = self.daily[:end][~self.is_fest[:end]]
        by_month = d.groupby(d.index.month).mean()
        return by_month / d.mean()

    def forecast(self, s, targets, with_month_index):
        end = s.index[-1].end_time.normalize()
        rate, lifts = self.normal_rate(end), self.lifts(end)
        idx = self.month_index(end) if with_month_index else None
        out = []
        for t in targets:
            days = pd.date_range(t.start_time, t.end_time.normalize())
            normal_days = (~self.is_fest.reindex(days, fill_value=False)).sum()
            f = normal_days * rate * (idx[t.month] if idx is not None else 1.0)
            for e in self.events.itertuples():
                win = pd.date_range(e.start, e.end)
                share = win.isin(days).sum() / len(win)
                if share:
                    lift = lifts.get(e.name)
                    f += (lift if lift is not None else len(win)) * rate * share
            out.append(f)
        return np.array(out)


def main():
    pd.set_option("display.width", 200)
    units = pd.read_parquet(s2.LINES_FILE) if s2.LINES_FILE.exists() else s2.fetch_units()
    m = s2.monthly(units)
    daily = units.groupby(units["sale_date"].dt.normalize())["pcs"].sum()
    daily = daily.reindex(pd.date_range(s2.FIRST_MONTH.start_time, "2027-12-31"), fill_value=0)
    daily = daily[daily.index <= units["sale_date"].max()]
    events = build_events(festival_dates())
    fm = FestivalModel(daily.reindex(pd.date_range(daily.index[0], "2027-12-31"), fill_value=0), events)

    s2.METHODS["Festival"] = lambda s, t: fm.forecast(s, t, with_month_index=False)
    s2.METHODS["Festival + month"] = lambda s, t: fm.forecast(s, t, with_month_index=True)

    end = s2.LAST_MONTH.end_time.normalize()
    print(f"Normal rate now: {fm.normal_rate(end):.2f} pcs/day. Festival lifts (in normal days):")
    print("  ", {k: round(v, 1) for k, v in fm.lifts(end).items() if v is not None})

    bt_ = s2.backtest(m["pcs"])
    print(f"\nTEST  {bt_['origin'].nunique()} tests per method, next {s2.H} months each")
    sc = s2.score(bt_)
    print(sc.to_string())

    table, acc = s2.prophet_check(m["pcs"])
    print("\nPROPHET CHECK  Feb-Jul 2026 (data up to Jan 2026)")
    print(table[["Actual", "Prophet", "Average 12 x season", "Festival", "Festival + month"]].round(0)
          .astype(int).T.assign(Total=lambda d: d.sum(axis=1)).to_string())
    print("   accuracy %:", acc.to_dict())

    # the months the calendar index gets wrong: Oct and Nov, one month ahead
    on = bt_[(bt_["h"] == 1) & bt_["month"].astype(str).str[5:].isin(["10", "11"])]
    print("\nOCT / NOV, forecast 1 month ahead vs actual")
    print(on.pivot(index="month", columns="method", values="forecast")
          [["Average 12 x season", "Festival", "Festival + month"]]
          .assign(Actual=on.groupby("month")["actual"].first()).round(0).astype(int).to_string())

    targets = [s2.LAST_MONTH + h for h in range(1, s2.H + 1)]
    print("\nNEXT 3 MONTHS (data to Oct 2026)")
    nxt = pd.DataFrame({k: np.maximum(s2.METHODS[k](m["pcs"], targets), 0)
                        for k in ["Average 12 x season", "Festival", "Festival + month"]},
                       index=[str(t) for t in targets]).round(0).astype(int)
    print(nxt.T.assign(Total=lambda d: d.sum(axis=1)).to_string())
    print(f"   Nov 2026 actual so far (1-24 Nov): {daily['2026-11'].sum():.0f} pcs")

    bt_.assign(origin=bt_["origin"].astype(str), month=bt_["month"].astype(str)).to_csv(
        s2.OUT / "step2b_backtest.csv", index=False)


if __name__ == "__main__":
    main()
