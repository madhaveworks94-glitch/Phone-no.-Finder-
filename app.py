import os
import pandas as pd
import streamlit as st

st.set_page_config(page_title="Business Number Finder", page_icon="📞", layout="centered")

# Load keys from Streamlit secrets into environment BEFORE importing the finder
def secret(name):
    try:
        return st.secrets[name]
    except Exception:
        return None

for k in ("GOOGLE_PLACES_KEY", "SERPAPI_KEY", "TWILIO_SID", "TWILIO_TOKEN"):
    v = secret(k)
    if v:
        os.environ[k] = v

import find_numbers  # noqa: E402

st.title("📞 Business Number Finder")
st.caption("Enter a brand name and address. Get every number found, with sources and a confidence score.")

# Optional password so strangers can't use up your API credits
app_pw = secret("APP_PASSWORD")
if app_pw:
    entered = st.text_input("Password", type="password")
    if entered != app_pw:
        st.info("Enter the password to continue.")
        st.stop()

if not os.getenv("GOOGLE_PLACES_KEY"):
    st.error("GOOGLE_PLACES_KEY is missing. Add it in the app's Secrets settings.")
    st.stop()

MAX_BULK = 50


def to_df(rows):
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df[["brand", "address", "number", "confidence", "sources",
                 "valid", "type", "carrier_check", "human_call_status"]]
    return df


tab1, tab2 = st.tabs(["One business", f"Many businesses (CSV, up to {MAX_BULK})"])

with tab1:
    brand = st.text_input("Brand / trademark name")
    address = st.text_area("Business address", height=80)
    if st.button("Find numbers", type="primary"):
        if not brand.strip() or not address.strip():
            st.warning("Please fill both fields.")
        else:
            with st.spinner("Searching Google Maps, website and web..."):
                rows = find_numbers.run(brand.strip(), address.strip())
            if rows:
                df = to_df(rows)
                st.success(f"{len(df)} number(s) found")
                st.dataframe(df, use_container_width=True)
                st.download_button("Download CSV", df.to_csv(index=False).encode("utf-8"),
                                   "numbers_found.csv", "text/csv")
            else:
                st.warning("No numbers found. Try a fuller address or the exact name on the signboard.")

with tab2:
    st.write("Upload a CSV with two columns named **brand** and **address**.")
    up = st.file_uploader("CSV file", type="csv")
    if up and st.button("Run all", type="primary"):
        src = pd.read_csv(up)
        src.columns = [c.strip().lower() for c in src.columns]
        if not {"brand", "address"} <= set(src.columns):
            st.error("CSV needs columns: brand, address")
        else:
            src = src.head(MAX_BULK)
            all_rows, bar = [], st.progress(0.0)
            for i, r in enumerate(src.itertuples(index=False), 1):
                try:
                    all_rows += find_numbers.run(str(r.brand), str(r.address))
                except Exception as e:
                    st.warning(f"{r.brand}: failed ({e})")
                bar.progress(i / len(src))
            if all_rows:
                df = to_df(all_rows)
                st.success(f"{len(df)} number(s) found across {len(src)} businesses")
                st.dataframe(df, use_container_width=True)
                st.download_button("Download CSV", df.to_csv(index=False).encode("utf-8"),
                                   "numbers_found.csv", "text/csv")
            else:
                st.warning("Nothing found.")

st.divider()
st.caption("Numbers come from public sources. Confidence is higher when several sources agree. "
           "Always confirm important numbers with a manual call.")
