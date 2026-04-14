import os
import pandas as pd
from paths import CSV_DIR

df = pd.read_csv(os.path.join(CSV_DIR, "ims-product-wise-breakdown-2026-04-03_20260403.csv"))

# rename first column
df = df.rename(columns={"FG Product": "product_name"})

# drop Total column if exists
if "Total" in df.columns:
    df = df.drop(columns=["Total"])

# convert wide → long
df_long = df.melt(
    id_vars=["product_name"],
    var_name="breakdown_date",
    value_name="qty"
)

# clean data
df_long = df_long[df_long["qty"] != 0]  # optional (remove zeros)

# add party name
df_long["party_name"] = "Production Unit 2 D&N Shift"

# convert date format
df_long["breakdown_date"] = pd.to_datetime(
    df_long["breakdown_date"], format="%d/%m/%Y"
).dt.strftime("%Y-%m-%d")

# reorder columns
df_long = df_long[["product_name", "party_name", "breakdown_date", "qty"]]

# save new CSV
df_long.to_csv(os.path.join(CSV_DIR, "ims_breakdown_clean.csv"), index=False)

print("✅ Done: ims_breakdown_clean.csv created")