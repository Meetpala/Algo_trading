from apex3.strategy.sizer import calculate_zerodha_intraday_charges
chg7 = calculate_zerodha_intraday_charges(2850.0, 2830.0, 7)
chg6 = calculate_zerodha_intraday_charges(2850.0, 2830.0, 6)
print(f"7 shares: stop_loss=Rs.140 + charges=Rs.{chg7:.2f} = total=Rs.{140+chg7:.2f} vs budget=Rs.150")
print(f"6 shares: stop_loss=Rs.120 + charges=Rs.{chg6:.2f} = total=Rs.{120+chg6:.2f} vs budget=Rs.150")
print(f"7 shares EXCEEDS budget ({140+chg7:.2f} > 150) -> correctly trimmed to 6")
print(f"6 shares WITHIN  budget ({120+chg6:.2f} <= 150) -> accepted")
print()
print("At Rs.18k (risk=Rs.180):")
chg9 = calculate_zerodha_intraday_charges(2850.0, 2830.0, 9)
chg8 = calculate_zerodha_intraday_charges(2850.0, 2830.0, 8)  # wait, trace says qty=7
chg7b = calculate_zerodha_intraday_charges(2850.0, 2830.0, 7)
for q, c in [(9,chg9),(8,chg8),(7,chg7b)]:
    total = q*20 + c
    print(f"  {q} shares: loss=Rs.{q*20} + charges=Rs.{c:.2f} = Rs.{total:.2f} vs budget=Rs.180 {'OK' if total<=180 else 'TRIM'}")
