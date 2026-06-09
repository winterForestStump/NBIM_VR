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
ticker_info = '/v1/query/ticker/' # Ticker meetings
input_file = 'data/tickers.parquet'
output_file = 'data/tickers_info.parquet'
failed_ticker = 'data/failed_tickers.parquet'

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('logs/tickers_info_query.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

def load_existing_data(output_file) -> pd.DataFrame:
    """Load existing company info data if available using DuckDB"""
    output_file = Path(output_file)
    if output_file.exists():
        try:
            # Use DuckDB to read parquet
            conn = duckdb.connect(':memory:')
            existing_df = conn.execute(f"SELECT * FROM '{output_file}'").fetchdf()
            conn.close()
            logger.info(f"Loaded existing data with {len(existing_df)} records")
            return existing_df
        except Exception as e:
            logger.warning(f"Failed to load existing data: {e}")
    return pd.DataFrame()

def should_scrape(ticker: str, existing_df: pd.DataFrame) -> bool:
        "Check if ticker needs to be queried"
        if existing_df.empty:
            return True
        # Check if ticker already exists
        mask = (existing_df['ticker'] == ticker)
        return not mask.any()
           
def query_ticker_info(output_file):
    logger.info(f"Loading input file: {input_file}")
    input_df = pd.read_parquet(input_file)
    logger.info(f"Total rows in input Parquet: {len(input_df)}")

    # Load existing data if available
    existing_df = load_existing_data(output_file)

    # Initialize DuckDB connection for appending
    conn = duckdb.connect(':memory:')

    # If output file exists, load it into DuckDB, otherwise create empty table
    output_path = Path(output_file)
    if output_path.exists():
        conn.execute(f"CREATE OR REPLACE TABLE tickers_info AS SELECT * FROM '{output_file}'")
        logger.info(f"Loaded existing table with {conn.execute('SELECT COUNT(*) FROM tickers_info').fetchone()[0]} records")
    else:
        conn.execute("CREATE TABLE tickers_info (ticker VARCHAR, country VARCHAR, id BIGINT, isin VARCHAR, meetingDate DATE, meetingId BIGINT, meetingType VARCHAR)")

    # Process each name
    skipped_count = 0
    processed_count = 0
    failed_tickers = []

    for index, row in tqdm(input_df.iterrows(), total=len(input_df), desc="Processing tickers info"):
        ticker = row.get('ticker', '')
        
        processed_count += 1

        # Check if we need to scrape this ticker
        if not should_scrape(ticker, existing_df):
            skipped_count += 1
            logger.debug(f"Skipping {ticker} - already exists")
            continue

        # Query the ticker info
        all_tickers_rows = []

        try:
            result = requests.get(url=f'{url}{ticker_info}{ticker}', headers=header)
            
            if result.status_code==429:
                logger.error("API rate limit exceeded (429) - stopping")
                break 

            if result.status_code != 200:
                logger.error(f"Request for {ticker} failed with status code {result.status_code}")
                failed_tickers.append(ticker)
                continue
            
            data_json = result.json()

            # Handle the response structure properly
            if 'status' in data_json and data_json['status'] == 'success':
                if 'companies' in data_json and data_json['companies']:
                    company_data = data_json['companies'][0]            
                    meetings_data = company_data.get('meetings', [])
                    
                    if meetings_data:
                        for meeting in meetings_data:
                            row_data = {
                                'ticker': ticker,
                                'country': company_data.get('country', ""),
                                'id': company_data.get('id', ""),
                                'isin': company_data.get('isin', ""), 
                                'meetingDate': meeting.get('meetingDate', ""),
                                'meetingId': meeting.get('meetingId', ""),
                                'meetingType': meeting.get('meetingType', "")
                            }
                            all_tickers_rows.append(row_data)
                    else:
                        # Company exists but no meetings
                        row_data = {
                            'ticker': ticker,
                            'country': company_data.get('country', ""),
                            'id': company_data.get('id', ""),
                            'isin': company_data.get('isin', ""), 
                            'meetingDate': "",
                            'meetingId': "",
                            'meetingType': ""
                        }
                        all_tickers_rows.append(row_data)
                    
                    processed_count += 1
                else:
                    failed_tickers.append(ticker)
                    logger.warning(f"No ticker data found for: {ticker}")
                    continue

            # add a guard against message being a string        
            elif 'message' in data_json and isinstance(data_json['message'], dict) and data_json['message'].get('messageString') == 'LimitExceeded':
                failed_tickers.append(ticker)
                logger.error("API limit exceeded")
                break
            else:
                failed_tickers.append(ticker)
                logger.warning(f"No ticker data found for: {ticker}")
                continue

        except Exception as e:
            logger.error(f"Unexpected error for {ticker}: {e}")
            failed_tickers.append(ticker)
            continue

        # Append to DuckDB table
        if all_tickers_rows:
            try:
                new_df = pd.DataFrame(all_tickers_rows)
                # Append to DuckDB table
                conn.register('temp_df', new_df)
                conn.execute("INSERT INTO tickers_info SELECT * FROM temp_df")
                conn.unregister('temp_df')
                
                # Update existing_df for duplicate checking
                existing_df = pd.concat([existing_df, new_df], ignore_index=True)
                
                # Save to Parquet file after each successful batch
                tmp_path = str(output_path) + ".tmp"
                conn.execute(f"COPY tickers_info TO '{tmp_path}' (FORMAT PARQUET)")
                shutil.move(tmp_path, output_file)
                logger.debug(f"Saved {len(all_tickers_rows)} records for {ticker}")
            except Exception as e:
                logger.error(f"Failed to save data to DuckDB: {e}")
                
    # Final save to Parquet
    try:
        tmp_path = str(output_path) + ".tmp"
        conn.execute(f"COPY tickers_info TO '{tmp_path}' (FORMAT PARQUET)")
        shutil.move(tmp_path, output_file)
        final_count = conn.execute("SELECT COUNT(*) FROM tickers_info").fetchone()[0]
        logger.info(f"Final dataset saved to {output_file} with {final_count} records")
    except Exception as e:
        logger.error(f"Failed to save final dataset: {e}")
    
    conn.close()
    
    logger.info("Scraping completed")
    logger.info(f"Total processed: {processed_count}")
    logger.info(f"Skipped (already exist): {skipped_count}")
    logger.info(f"Failed: {len(failed_tickers)}, company names saved to {failed_ticker}")
    
    if failed_tickers:
        failed_companies_df = pd.DataFrame(failed_tickers, columns=['failed_ticker'])
        failed_companies_df.drop_duplicates(inplace=True)
        
        # Append to failed names Parquet file
        failed_path = Path(failed_ticker)
        if failed_path.exists():
            existing_failed = pd.read_parquet(failed_path)
            combined_failed = pd.concat([existing_failed, failed_companies_df], ignore_index=True)
            combined_failed.drop_duplicates(inplace=True)
            combined_failed.to_parquet(failed_path, index=False)
        else:
            failed_companies_df.to_parquet(failed_path, index=False)
        
        logger.info(f"Failed tickers saved to {failed_ticker}")

def main():
    logger.info("Starting tickers info quering")
    query_ticker_info(output_file)

if __name__ == "__main__":
    main()
