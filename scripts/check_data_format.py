import pandas as pd
df = pd.read_csv('scratch_data/TRENT.csv')
print('Columns:', df.columns.tolist())
print('First row:', df.iloc[0].to_dict())
print('Total rows:', len(df))
df2 = pd.read_csv('scratch_data_2y/TRENT.csv', header=0,
    names=['ts','open','high','low','close','volume'])
print('\n2y format - Columns:', df2.columns.tolist())
print('2y first row:', df2.iloc[0].to_dict())
