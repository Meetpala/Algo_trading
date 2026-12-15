import pandas as pd
from datetime import date

df = pd.read_csv('scratch_data_2y/TRENT.csv', header=0,
    names=['ts','open','high','low','close','volume'], parse_dates=['ts'])
df['ts'] = pd.to_datetime(df['ts'], utc=False)
if df['ts'].dt.tz is not None:
    df['ts'] = df['ts'].dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
df['volume'] = pd.to_numeric(df['volume'], errors='coerce')

# Check volumes on 2026-09-07 (known TRENT TARGET_HIT day)
day = date(2026, 9, 7)
today = df[df['ts'].dt.date == day]
prior = df[df['ts'].dt.date < day].tail(20)

print("TRENT 2026-09-07 entry-window volumes (09:35-12:00):")
entry = today[(today['ts'].dt.time >= __import__('datetime').time(9,35)) &
               (today['ts'].dt.time <= __import__('datetime').time(12,0))]
for _, r in entry.head(15).iterrows():
    rvol = r['volume'] / prior['volume'].mean() if prior['volume'].mean() > 0 else 0
    print(f"  {r['ts'].time()} V={int(r['volume']):>8,}  rvol={rvol:.2f}x  C={r['close']:.2f}")

print(f"\nPrior 20-bar 5m avg vol: {prior['volume'].mean():.0f}")
print(f"Max vol on day: {today['volume'].max():,.0f}")
print(f"Max rvol: {today['volume'].max() / prior['volume'].mean():.2f}x")

# Also check: does the data actually have good volumes or is it normalized/scaled?
print(f"\nAll prior vol stats: mean={prior['volume'].mean():.0f} min={prior['volume'].min():.0f} max={prior['volume'].max():.0f}")

# Check another confirmed trade day: 2026-11-30 HINDUNILVR
df2 = pd.read_csv('scratch_data_2y/HINDUNILVR.csv', header=0,
    names=['ts','open','high','low','close','volume'], parse_dates=['ts'])
df2['ts'] = pd.to_datetime(df2['ts'], utc=False)
if df2['ts'].dt.tz is not None:
    df2['ts'] = df2['ts'].dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
df2['volume'] = pd.to_numeric(df2['volume'], errors='coerce')

day2 = date(2026, 11, 30)
today2 = df2[df2['ts'].dt.date == day2]
prior2 = df2[df2['ts'].dt.date < day2].tail(20)
entry2 = today2[(today2['ts'].dt.time >= __import__('datetime').time(9,35)) &
                 (today2['ts'].dt.time <= __import__('datetime').time(12,0))]
print(f"\nHINDUNILVR 2026-11-30 (known TARGET_HIT trade):")
for _, r in entry2.head(10).iterrows():
    rvol = r['volume'] / prior2['volume'].mean() if prior2['volume'].mean() > 0 else 0
    print(f"  {r['ts'].time()} V={int(r['volume']):>7,}  rvol={rvol:.2f}x  C={r['close']:.2f}")
print(f"Prior 20-bar avg: {prior2['volume'].mean():.0f}")
