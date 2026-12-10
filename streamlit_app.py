import io
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st


DATABASE_PATH = Path(__file__).resolve().parent / "data" / "meetings_info.parquet"
CATEGORICAL_LIMIT = 50
PAGE_SIZE = 100
HIDDEN_FILTER_COLUMNS = {
    "itemOnAgendaId",
    "managementRec",
    "proposalNumber",
    "proposalSequence",
    "proposalText",
    "voteInstruction",
    "voterRationale",
    "globalVotingGuidelines",
}

st.markdown(
    """
    <style>
    .st-key-disclaimer,
    .st-key-disclaimer * {
        font-size: 0.80rem !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

@st.cache_data(show_spinner="Loading meeting records...")
def load_meetings(database_path: str, modified_time: float) -> pd.DataFrame:
    meetings = pd.read_parquet(database_path)

    if "meetingDate" in meetings.columns:
        meetings["meetingDate"] = pd.to_datetime(
            meetings["meetingDate"], errors="coerce"
        )

    for column in ("companyId", "meetingId"):
        if column in meetings.columns:
            numeric_values = pd.to_numeric(meetings[column], errors="coerce")
            if (meetings[column].isna() | numeric_values.notna()).all():
                meetings[column] = numeric_values.astype("Int64")

    return meetings


def dataframe_to_csv(data: pd.DataFrame) -> io.BytesIO:
    csv_buffer = io.BytesIO()
    data.to_csv(csv_buffer, index=False, encoding="utf-8-sig")
    csv_buffer.seek(0)
    return csv_buffer


def filter_meetings(data: pd.DataFrame) -> pd.DataFrame:
    row_mask = pd.Series(True, index=data.index)

    st.sidebar.subheader("Choose the filter")

    for column in data.columns:
        if column in HIDDEN_FILTER_COLUMNS:
            continue

        values = data[column]
        column_mask = pd.Series(True, index=data.index)
        filter_active = False

        with st.sidebar.expander(column):
            include_missing = False
            if values.isna().any():
                include_missing = st.checkbox(
                    "Include rows with no value",
                    value=True,
                    key=f"missing_{column}",
                )

            if column == "companyName":
                query = st.text_input(
                    "Company name starts with",
                    key=f"filter_{column}_query",
                )
                filter_key = f"filter_{column}"
                selected_companies = st.session_state.get(filter_key, [])
                if isinstance(selected_companies, str):
                    selected_companies = [selected_companies]
                matches = []
                if query:
                    matches = [
                        name
                        for name in values.dropna().unique().tolist()
                        if str(name).casefold().startswith(query.casefold())
                    ]
                options = sorted(
                    set(selected_companies).union(matches),
                    key=lambda name: str(name).casefold(),
                )
                if options:
                    selected = st.multiselect(
                        "Matching companies",
                        options=options,
                        key=filter_key,
                    )
                    if selected:
                        column_mask = values.isin(selected)
                        filter_active = True
                if query and not matches:
                    st.caption("No companies start with that text.")
            elif column in ("companyId", "meetingId"):
                exact_value = st.text_input(
                    "Exact number",
                    key=f"filter_{column}",
                )
                if exact_value:
                    if exact_value.isdecimal():
                        column_mask = values == int(exact_value)
                        filter_active = True
                    else:
                        st.error("Enter a whole number.")
            elif pd.api.types.is_bool_dtype(values.dtype):
                choices = sorted(values.dropna().unique().tolist())
                selected = st.multiselect(
                    "Values",
                    options=choices,
                    key=f"filter_{column}",
                )
                if selected:
                    column_mask = values.isin(selected)
                    filter_active = True
            elif pd.api.types.is_numeric_dtype(values.dtype):
                available = values.dropna()
                if available.empty:
                    st.caption("No values to filter.")
                    continue
                minimum = available.min().item()
                maximum = available.max().item()
                if minimum < maximum:
                    selected_range = st.slider(
                        "Range",
                        min_value=minimum,
                        max_value=maximum,
                        value=(minimum, maximum),
                        key=f"filter_{column}",
                    )
                    column_mask = values.between(*selected_range)
                    filter_active = True
                else:
                    st.caption(f"Only value: {minimum}")
            elif pd.api.types.is_datetime64_any_dtype(values.dtype):
                available = values.dropna()
                if available.empty:
                    st.caption("No dates to filter.")
                    continue
                minimum = available.min().date()
                maximum = available.max().date()
                selected_dates = st.date_input(
                    "Date range",
                    value=(minimum, maximum),
                    min_value=minimum,
                    max_value=maximum,
                    key=f"filter_{column}",
                )
                if isinstance(selected_dates, (tuple, list)):
                    if len(selected_dates) == 2:
                        start_date, end_date = selected_dates
                        column_mask = values.between(
                            pd.Timestamp(start_date), pd.Timestamp(end_date)
                        )
                        filter_active = True
                    elif len(selected_dates) == 1:
                        column_mask = values.dt.date == selected_dates[0]
                        filter_active = True
                elif isinstance(selected_dates, date):
                    column_mask = values.dt.date == selected_dates
                    filter_active = True
            else:
                options = sorted(values.dropna().unique().tolist(), key=str)
                if len(options) <= CATEGORICAL_LIMIT:
                    selected = st.multiselect(
                        "Values",
                        options=options,
                        key=f"filter_{column}",
                    )
                    if selected:
                        column_mask = values.isin(selected)
                        filter_active = True
                else:
                    query = st.text_input(
                        "Contains (case-insensitive)",
                        key=f"filter_{column}",
                    )
                    if query:
                        column_mask = values.astype("string").str.contains(
                            query, case=False, regex=False, na=False
                        )
                        filter_active = True

            if filter_active and include_missing:
                column_mask = column_mask | values.isna()

        row_mask &= column_mask

    return data.loc[row_mask]


def set_result_page(page: int) -> None:
    st.session_state["result_page"] = page


def main() -> None:
    st.set_page_config(page_title="NBIM Voting Records", layout="wide")
    st.title("NBIM Voting Records")
    st.write(
        "Filter meeting records by the available filters, then download the results as CSV."
    )

    if not DATABASE_PATH.is_file():
        st.error(f"Database file not found: {DATABASE_PATH}")
        st.stop()

    meetings = load_meetings(str(DATABASE_PATH), DATABASE_PATH.stat().st_mtime)
    if meetings.empty:
        st.warning("The database contains no meeting records.")
        st.stop()

    filtered = filter_meetings(meetings)

    if filtered.empty:
        st.info("No rows match the selected filters.")
    else:
        page_count = (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE
        current_page = min(
            max(int(st.session_state.get("result_page", 1)), 1),
            page_count,
        )
        st.session_state["result_page"] = current_page

        first_col, previous_col, page_col, total_col, next_col, last_col = (
            st.columns([1, 1, 1.2, 0.5, 1, 1], vertical_alignment="center")
        )
        first_col.button(
            "First",
            width="stretch",
            disabled=current_page == 1,
            on_click=set_result_page,
            args=(1,),
        )
        previous_col.button(
            "Previous",
            width="stretch",
            disabled=current_page == 1,
            on_click=set_result_page,
            args=(current_page - 1,),
        )

        current_page = page_col.number_input(
            "Current page",
            min_value=1,
            max_value=page_count,
            step=1,
            key="result_page",
            label_visibility="collapsed",
        )
        total_col.markdown(f"/ {page_count}")
        next_col.button(
            "Next",
            width="stretch",
            disabled=current_page == page_count,
            on_click=set_result_page,
            args=(current_page + 1,),
        )
        last_col.button(
            "Last",
            width="stretch",
            disabled=current_page == page_count,
            on_click=set_result_page,
            args=(page_count,),
        )

        start = (int(current_page) - 1) * PAGE_SIZE
        st.dataframe(
            filtered.iloc[start : start + PAGE_SIZE],
            width="stretch",
            height=600,
            hide_index=True,
        )

        st.download_button(
            "Download filtered results as CSV",
            data=lambda: dataframe_to_csv(filtered),
            file_name="nbim_meetings_filtered.csv",
            mime="text/csv",
        )

    st.write(f"{len(filtered):,} of {len(meetings):,} rows")

    st.divider()
    st.markdown(
        """
        <style>
        .st-key-disclaimer,
        .st-key-disclaimer * {
            font-size: 0.85rem !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    with st.container(key="disclaimer"):
        st.markdown(
            """
### Disclaimer
This is an educational project and by no means should it be regarded as fully correct. No reliance should be placed on this information or its accuracy. 
This is an independent educational project and is not affiliated with, endorsed by, or sponsored by Norges Bank Investment Management (NBIM). The data presented here was collected through requests to NBIM’s official voting records API, in accordance with its API access information. NBIM’s website and official API are the authoritative sources for this information. 
Please consult them directly for the latest and most accurate records.
        """
        )



if __name__ == "__main__":
    main()
