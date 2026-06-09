import os
from pathlib import Path
import logging
import requests
import json
import pandas as pd
import duckdb
from tqdm import tqdm
from dotenv import load_dotenv
import tempfile, shutil
load_dotenv()


nbim_api = os.getenv('NBIM_API_KEY')
url = 'https://vd.a.nbim.no'
header = {'x-api-key': nbim_api}
meetings_info = '/v1/query/meeting/' 
input_file = 'data/company_info.parquet'         # To request meeting info from the company_info file
input_file_tickers = 'data/tickers_info.parquet' # To request meeting info from the ticker_info file
output_file = 'data/meetings_info.parquet'
failed_names = 'data/failed_meetings.parquet'

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('logs/meetings_info_query.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

def load_existing_data(output_file) -> pd.DataFrame:
    """Load existing meetings info data using DuckDB"""
    output_file = Path(output_file)
    if output_file.exists():
        try:
            conn = duckdb.connect(':memory:')
            # Cast to BIGINT; meetings_info stores meetingId as object/string
            existing_df = conn.execute(
                f"SELECT DISTINCT TRY_CAST(meetingId AS BIGINT) AS meetingId "
                f"FROM '{output_file}' WHERE TRY_CAST(meetingId AS BIGINT) IS NOT NULL"
            ).fetchdf()
            conn.close()
            logger.info(f"Loaded {len(existing_df)} existing meeting IDs")
            return existing_df
        except Exception as e:
            logger.warning(f"Failed to load existing data: {e}")
    return pd.DataFrame(columns=['meetingId'])


def should_scrape(meeting_id, existing_df: pd.DataFrame) -> bool:
    """Check if meeting_id needs to be queried"""
    if existing_df.empty:
        return True
    try:
        mid = int(float(meeting_id))  # handles both int and float representations
    except (ValueError, TypeError):
        logger.warning(f"Could not parse meetingId: {meeting_id!r}, skipping")
        return False
    return not (existing_df['meetingId'] == mid).any()

def merge_company_and_ticker_data_duckdb():
    """Merge company info and ticker info using DuckDB SQL (most efficient)"""
    logger.info("Merging company info and ticker info using DuckDB...")
    
    conn = duckdb.connect(':memory:')
    
    # Create tables from parquet files
    conn.execute(f"CREATE TABLE companies AS SELECT * FROM '{input_file}'")
    conn.execute(f"CREATE TABLE tickers AS SELECT * FROM '{input_file_tickers}'")
    
    # Get counts
    companies_count = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    tickers_count = conn.execute("SELECT COUNT(*) FROM tickers").fetchone()[0]
    logger.info(f"Companies: {companies_count} records")
    logger.info(f"Tickers: {tickers_count} records")
    
    # Merge using SQL
    combined_df = conn.execute("""
        -- First take all companies
        SELECT 
            company,
            name,
            country,
            ticker,
            id,
            isin,
            meetingDate,
            meetingId,
            meetingType
        FROM companies
        
        UNION ALL
        
        -- Then add tickers that are not already in companies (by ISIN)
        SELECT 
            t.ticker AS company,  -- Use ticker as company name
            '' AS name,            -- Empty string for name
            t.country,
            t.ticker,
            t.id,
            t.isin,
            t.meetingDate,
            t.meetingId,
            t.meetingType
        FROM tickers t
        LEFT JOIN companies c ON t.isin = c.isin
        WHERE c.isin IS NULL  -- Only tickers not in companies
        
    """).fetchdf()
    
    # Remove any potential duplicates (keep first - which will be from companies)
    combined_df = combined_df.drop_duplicates(subset=['meetingId'], keep='first')
    
    logger.info(f"Final combined dataset: {len(combined_df)} records")
    logger.info(f"  - Unique meeting IDs in final dataset: {combined_df['meetingId'].nunique()}")
    
    empty_names = combined_df[combined_df['name'] == ''].shape[0]
    if empty_names > 0:
        logger.info(f"Records with empty 'name' field (from tickers): {empty_names}")
    
    conn.close()
    return combined_df

def initialize_meetings_table(conn):
    """Create meetings table with appropriate data types"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meetings_info (
            companyId BIGINT,
            companyName VARCHAR,
            companyTicker VARCHAR,
            isin VARCHAR,
            meetingDate DATE,
            meetingId BIGINT,
            meetingType VARCHAR,
            itemOnAgendaId VARCHAR,
            managementRec VARCHAR,
            proponent VARCHAR,
            proposalNumber VARCHAR,
            proposalSequence VARCHAR,
            proposalText VARCHAR,
            voteInstruction VARCHAR,
            voterRationale VARCHAR,
            globalVotingGuidelines VARCHAR
        )
    """)

def save_to_parquet(conn, output_file):
    """Save table to parquet file"""
    output_path = Path(output_file)
    tmp_path = str(output_path) + ".tmp"
    conn.execute(f"COPY meetings_info TO '{tmp_path}' (FORMAT PARQUET)")
    shutil.move(tmp_path, output_file)
    count = conn.execute("SELECT COUNT(*) FROM meetings_info").fetchone()[0]
    logger.info(f"Saved {count} records to {output_file}")

def query_meetings_info(output_file):
    # First, merge company and ticker data
    combined_input_df = merge_company_and_ticker_data_duckdb()
    
    logger.info(f"Processing {len(combined_input_df)} total records from merged dataset")
    
    # Load existing data if available
    existing_df = load_existing_data(output_file)
    
    # Initialize DuckDB connection
    conn = duckdb.connect(':memory:')
    
    # Create or load existing table
    output_path = Path(output_file)
    if output_path.exists():
        conn.execute(f"CREATE TABLE meetings_info AS SELECT * FROM '{output_file}'")
        logger.info(f"Loaded existing table with {conn.execute('SELECT COUNT(*) FROM meetings_info').fetchone()[0]} records")
    else:
        initialize_meetings_table(conn)
    
    # Process each record
    skipped_count = 0
    processed_count = 0
    failed_meetings = []
    batch_data = []  # Store records for batch insert
    
    for index, row in tqdm(combined_input_df.iterrows(), total=len(combined_input_df), desc="Processing meetings info"):
        meeting_id = row.get('meetingId', '')
        
        # Skip if no meeting ID
        if pd.isna(meeting_id) or meeting_id == '':
            logger.debug(f"Skipping row {index} - no meeting ID")
            skipped_count += 1
            continue
        
        # Check if we need to scrape this meeting_id
        if not should_scrape(meeting_id, existing_df):
            skipped_count += 1
            logger.debug(f"Skipping meetingId {meeting_id} - already exists")
            continue
        
        # Query the meeting info
        try:
            result = requests.get(url=f'{url}{meetings_info}{meeting_id}', headers=header)
            
            if result.status_code == 429:
                logger.error("API rate limit exceeded (429) - stopping")
                break
            
            if result.status_code != 200:
                logger.error(f"Request for meetingId {meeting_id} failed with status code {result.status_code}")
                failed_meetings.append(meeting_id)
                continue
            
            data_json = result.json()
            
            if data_json.get('status') == 'success' and 'meeting' in data_json:
                meeting = data_json['meeting']
                meeting_votes = meeting.get('meetingVotes', [])
                
                # Create base meeting info
                base_info = {
                    'companyId': meeting.get('companyId', ''),
                    'companyName': meeting.get('companyName', ''),
                    'companyTicker': meeting.get('companyTicker', ''),
                    'isin': meeting.get('isin', ''),
                    'meetingDate': meeting.get('meetingDate', ''),
                    'meetingId': meeting.get('meetingId', ''),
                    'meetingType': meeting.get('meetingType', '')
                }
                
                # If there are votes, create one row per vote
                if meeting_votes:
                    for vote in meeting_votes:
                        meeting_row = base_info.copy()
                        meeting_row.update({
                            'itemOnAgendaId': vote.get('itemOnAgendaId', ''),
                            'managementRec': vote.get('managementRec', ''),
                            'proponent': vote.get('proponent', ''),
                            'proposalNumber': vote.get('proposalNumber', ''),
                            'proposalSequence': vote.get('proposalSequence', ''),
                            'proposalText': vote.get('proposalText', ''),
                            'voteInstruction': vote.get('voteInstruction', ''),
                            'voterRationale': vote.get('voterRationale', ''),
                            'globalVotingGuidelines': vote.get('globalVotingGuidelines', '')
                        })
                        batch_data.append(meeting_row)
                else:
                    # No votes, still create a row with vote info as NULL
                    meeting_row = base_info.copy()
                    meeting_row.update({
                        'itemOnAgendaId': '',
                        'managementRec': '',
                        'proponent': '',
                        'proposalNumber': '',
                        'proposalSequence': '',
                        'proposalText': '',
                        'voteInstruction': '',
                        'voterRationale': '',
                        'globalVotingGuidelines': ''
                    })
                    batch_data.append(meeting_row)
                
                processed_count += 1
                
                # Insert in batches of 100 for better performance
                if len(batch_data) >= 100:
                    insert_batch_data(conn, batch_data)
                    # Only append the meetingId column to keep existing_df consistent
                    new_ids = pd.DataFrame({'meetingId': [int(float(r['meetingId'])) for r in batch_data]})
                    existing_df = pd.concat([existing_df, new_ids], ignore_index=True)
                    batch_data = []
                    save_to_parquet(conn, output_file)
                    
            else:
                logger.warning(f"No meeting data found for meetingId: {meeting_id}")
                failed_meetings.append(meeting_id)
                continue
                
        except Exception as e:
            logger.error(f"Unexpected error for meetingId {meeting_id}: {e}")
            failed_meetings.append(meeting_id)
            continue
    
    # Insert any remaining batch data
    if batch_data:
        insert_batch_data(conn, batch_data)
    
    # Final save to Parquet
    save_to_parquet(conn, output_file)
    
    conn.close()
    
    logger.info("Scraping completed")
    logger.info(f"Total processed: {processed_count}")
    logger.info(f"Skipped (already exist): {skipped_count}")
    logger.info(f"Failed: {len(failed_meetings)}")
    
    # Save failed meetings
    if failed_meetings:
        save_failed_meetings(failed_meetings)

def insert_batch_data(conn, batch_data):
    """Insert batch of data into DuckDB table"""
    if not batch_data:
        return
    
    try:
        batch_df = pd.DataFrame(batch_data)
        conn.register('temp_batch', batch_df)
        conn.execute("""
            INSERT INTO meetings_info 
            SELECT * FROM temp_batch
        """)
        conn.unregister('temp_batch')
        logger.debug(f"Inserted {len(batch_data)} records")
    except Exception as e:
        logger.error(f"Failed to insert batch data: {e}")

def save_failed_meetings(failed_meetings):
    """Save failed meeting IDs to parquet file"""
    failed_df = pd.DataFrame(failed_meetings, columns=['failed_meeting_id'])
    failed_df.drop_duplicates(inplace=True)

    failed_path = Path(failed_names)
    if failed_path.exists():
        conn = duckdb.connect(':memory:')
        existing_failed = conn.execute(f"SELECT * FROM '{failed_path}'").fetchdf()
        conn.close()
        combined_failed = pd.concat([existing_failed, failed_df], ignore_index=True)
        combined_failed.drop_duplicates(inplace=True)
        combined_failed.to_parquet(failed_path, index=False)
        total = len(combined_failed)
    else:
        failed_df.to_parquet(failed_path, index=False)
        total = len(failed_df)

    logger.info(f"Failed meetings saved to {failed_names} (total: {total})")


def main():
    logger.info("Starting meetings info querying")
    query_meetings_info(output_file)

if __name__ == "__main__":
    main()