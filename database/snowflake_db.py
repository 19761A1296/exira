import os
import re

import pandas as pd
import pymysql
from dotenv import load_dotenv

load_dotenv()

TABLE_NAME         = os.getenv("VELODB_TRADE_TABLE_NAME", "").strip()
COMPANY_TABLE_NAME = os.getenv("VELODB_COMPANY_TABLE_NAME", "").strip()

COL_S_COMPANY = "SELLER_COMPANY"
COL_B_COMPANY = "BUYER_COMPANY"

SELECTED_COLUMNS = [
    "TTYPE",
    "SELLER_COMPANY","SELLER_ADDRESS","SELLER_CITY","SELLER_STATE","SELLER_COUNTRY","PORT_OF_ORIGIN","COUNTRY_OF_ORIGIN",
    "HS_CODE",
    "UNIT","QUANTITY",
    "BUYER_COMPANY","BUYER_ADDRESS","BUYER_CITY","BUYER_STATE","BUYER_COUNTRY","PORT_OF_DESTINATION","COUNTRY_OF_DESTINATION",
    "LAST_MODIFIED",
    "PRODUCT_DESCRIPTION",
    "PRODUCT_DESCRIPTION_NORM",
    "PROD_ATTR"
]
SELECTED_COLUMNS_STR = ", ".join(SELECTED_COLUMNS)

# How much of a company's trade is read to build its profile: the newest shipments.
PROFILE_MONTHS        = int(os.getenv("PROFILE_MONTHS", "36") or "36")
PROFILE_MAX_ROWS      = int(os.getenv("PROFILE_MAX_ROWS", "20000") or "20000")
PROFILE_QUERY_SECONDS = int(os.getenv("PROFILE_QUERY_SECONDS", "180") or "180")


def _get_conn():
    # VeloDB (Apache Doris) speaks the MySQL protocol
    return pymysql.connect(
        host=os.environ["VELODB_HOST"].strip(),
        port=int(os.environ["VELODB_PORT"]),
        user=os.environ["VELODB_USER"].strip(),
        password=os.environ["VELODB_PASSWORD"],
        database=os.getenv("VELODB_DATABASE", "").strip() or None,
        charset="utf8mb4",
        connect_timeout=30,
    )


def companies_list(company_name, limit=500, country=None, hs2=None):
    # hs2 is kept for signature compatibility; the company master table has no HS data
    q = (company_name or "").strip().upper()
    if not q:
        return []

    def esc(text):
        # backslash is the default LIKE escape character in VeloDB/Doris
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    params = {"company": f"%{esc(q)}%"}

    country = (country or "").strip().upper()
    country_clause = ""
    if country:
        params["country"] = f"%{esc(country)}%"
        country_clause = " AND UPPER(TRIM(selected_country)) LIKE %(country)s"

    limit = max(1, min(int(limit), 1000))

    query = f"""
        SELECT DISTINCT TRIM(name) AS name
        FROM {COMPANY_TABLE_NAME}
        WHERE name IS NOT NULL
          AND TRIM(name) <> ''
          AND UPPER(name) LIKE %(company)s
          {country_clause}
        ORDER BY name
        LIMIT {limit}
    """
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    return [r[0] for r in rows]

_THIS_COMPANY = f"({COL_S_COMPANY} = %(company)s OR {COL_B_COMPANY} = %(company)s)"


def build_query(company_name="", since=None):
    """(sql, params) for run_query. The name travels as a parameter and never inside the SQL text,
    so a name with a quote in it (MACY'S) works, and typed SQL is only ever a name.
    since: first day to read. run_query fills it in."""
    company = (company_name or "").strip()
    if not company:
        # without a name this would read the whole trade table
        raise ValueError("A company name is needed to read its shipments.")

    params = {"company": company}
    start = ""
    if since:
        params["since"] = since
        start = " AND SHIPPING_DATE >= %(since)s"

    sql = (
        f"SELECT {SELECTED_COLUMNS_STR} FROM {TABLE_NAME}"
        f" WHERE {_THIS_COMPANY}{start}"
        f" LIMIT {PROFILE_MAX_ROWS}"
    )
    return sql, params


def _newest_months_start(company):
    """First day of the newest months that together hold PROFILE_MAX_ROWS shipments. None when there are none.
    Counting per month is quick. Reading or sorting every shipment of a big company is not."""
    recent = f" AND SHIPPING_DATE >= DATE_SUB(CURDATE(), INTERVAL {PROFILE_MONTHS} MONTH)"
    for period in (recent, ""):
        # second round without a start date: a company that traded earlier still gets its profile
        months = _read(
            f"SELECT DATE_FORMAT(SHIPPING_DATE, '%%Y-%%m-01') AS FIRST_DAY, COUNT(*) AS SHIPMENTS"
            f" FROM {TABLE_NAME} WHERE {_THIS_COMPANY}{period}"
            f" GROUP BY FIRST_DAY ORDER BY FIRST_DAY DESC",
            {"company": company},
        )
        months = months[months["FIRST_DAY"].notna()]
        if not months.empty:
            enough = months["SHIPMENTS"].astype(int).cumsum() >= PROFILE_MAX_ROWS
            return months["FIRST_DAY"].iloc[int(enough.values.argmax()) if enough.any() else -1]
    return None


def run_query(query):
    """query: the (sql, params) of build_query, or plain SQL text."""
    if not isinstance(query, tuple):
        return _read(query)

    sql, params = query
    if "since" not in params:
        since = _newest_months_start(params["company"])
        if since is None:
            return pd.DataFrame(columns=SELECTED_COLUMNS)
        sql, params = build_query(params["company"], since)
    return _read(sql, params)


def _read(sql, params=None):
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # the server stops a query that takes too long, instead of letting the user wait for ever
            cur.execute(f"SET query_timeout = {PROFILE_QUERY_SECONDS}")
            cur.execute(sql, params)

            rows = cur.fetchall()
            columns = [desc[0] for desc in cur.description]

        return pd.DataFrame(rows, columns=columns)
    finally:
        conn.close()


if __name__ == "__main__":

    # q = "AB"
    # result = companies_list(q, limit=10)
    # print(f"Companies matching '{q}':", result)

    query = build_query("EXAMPLE EXPORTS PVT LTD")
    print("QUERY:", query)
    # query = f"SELECT {SELECTED_COLUMNS_STR} FROM {TABLE_NAME} LIMIT 100"
    df = run_query(query)
    # #print(df.columns.tolist())
    print("Row count:", df.shape)
    # output_path = "C:\\Users\\TDB\\Desktop\\shahi_imports_exports.xlsx"
    # df.to_excel(output_path, index=False)
    # print(df.to_string(index=False))


































