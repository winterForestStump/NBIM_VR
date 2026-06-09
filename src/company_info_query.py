import os
from pathlib import Path
import logging
import requests
import json
import pandas as pd
import duckdb
from tqdm import tqdm
from dotenv import load_dotenv
load_dotenv()


nbim_api = os.getenv('NBIM_API_KEY')
url = 'https://vd.a.nbim.no'
header = {'x-api-key': nbim_api}
comp_info = '/v1/query/company/' # Company meetings
input_file = 'data/company_names.parquet'
output_file = 'data/company_info.parquet'
failed_names = 'data/failed_names.parquet'

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('logs/company_info_query.log'),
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

def should_scrape(company_name: str, existing_df: pd.DataFrame) -> bool:
    "Check if name needs to be queried"
    if existing_df.empty:
        return True
    # Check if name already exists
    mask = (existing_df['name'] == company_name)  # Changed from 'name' to 'company'
    return not mask.any()
           
def query_company_info(output_file):
    logger.info(f"Loading input file: {input_file}")
    input_df = pd.read_parquet(input_file)
    logger.info(f"Total rows in input Parquet file: {len(input_df)}")

    # Load existing data if available
    existing_df = load_existing_data(output_file)
    
    # Initialize DuckDB connection for appending
    conn = duckdb.connect(':memory:')
    
    # If output file exists, load it into DuckDB, otherwise create empty table
    output_path = Path(output_file)
    if output_path.exists():
        conn.execute(f"CREATE OR REPLACE TABLE company_info AS SELECT * FROM '{output_file}'")
        logger.info(f"Loaded existing table with {conn.execute('SELECT COUNT(*) FROM company_info').fetchone()[0]} records")
    else:
        conn.execute("CREATE TABLE company_info (company VARCHAR, name VARCHAR, country VARCHAR, ticker VARCHAR, id BIGINT, isin VARCHAR, meetingDate DATE, meetingId BIGINT, meetingType VARCHAR)")

    # Process each name
    skipped_count = 0
    processed_count = 0
    failed_companies = []

    for index, row in tqdm(input_df.iterrows(), total=len(input_df), desc="Processing companies info"):
        company_name = row.get('name', '')
        
        processed_count += 1

        # Check if we need to scrape this name
        if not should_scrape(company_name, existing_df):
            skipped_count += 1
            logger.debug(f"Skipping {company_name} - already exists")
            continue

        # Query the company info
        all_company_rows = []

        try:
            result = requests.get(url=f'{url}{comp_info}{company_name}', headers=header)
            
            if result.status_code == 429:
                logger.error("API rate limit exceeded (429) - stopping")
                break 

            if result.status_code != 200:
                logger.error(f"Request for {company_name} failed with status code {result.status_code}")
                failed_companies.append(company_name)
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
                                'company': company_name,
                                'name': company_data.get('name', ""),
                                'country': company_data.get('country', ""),
                                'ticker': company_data.get('Ticker', ""),
                                'id': company_data.get('id', ""),
                                'isin': company_data.get('isin', ""), 
                                'meetingDate': meeting.get('meetingDate', ""),
                                'meetingId': meeting.get('meetingId', ""),
                                'meetingType': meeting.get('meetingType', "")
                            }
                            all_company_rows.append(row_data)
                    else:
                        # Company exists but no meetings
                        row_data = {
                            'company': company_name,
                            'name': company_data.get('name', ""),
                            'country': company_data.get('country', ""),
                            'ticker': company_data.get('Ticker', ""),
                            'id': company_data.get('id', ""),
                            'isin': company_data.get('isin', ""), 
                            'meetingDate': "",
                            'meetingId': "",
                            'meetingType': ""
                        }
                        all_company_rows.append(row_data)
                    
                    processed_count += 1
                else:
                    failed_companies.append(company_name)
                    logger.warning(f"No company data found for: {company_name}")
                    continue
                    
            elif 'message' in data_json and data_json.get('message', {}).get('messageString') == 'LimitExceeded':
                failed_companies.append(company_name)
                logger.error("API limit exceeded")
                break
            else:
                failed_companies.append(company_name)
                logger.warning(f"No company data found for: {company_name}")
                continue

        except Exception as e:
            logger.error(f"Unexpected error for {company_name}: {e}")
            failed_companies.append(company_name)
            continue

        # Append to DuckDB table
        if all_company_rows:
            try:
                new_df = pd.DataFrame(all_company_rows)
                # Append to DuckDB table
                conn.register('temp_df', new_df)
                conn.execute("INSERT INTO company_info SELECT * FROM temp_df")
                conn.unregister('temp_df')
                
                # Update existing_df for duplicate checking
                existing_df = pd.concat([existing_df, new_df], ignore_index=True)
                
                # Save to Parquet file after each successful batch
                conn.execute(f"COPY company_info TO '{output_file}' (FORMAT PARQUET)")
                logger.debug(f"Saved {len(all_company_rows)} records for {company_name}")
            except Exception as e:
                logger.error(f"Failed to save data to DuckDB: {e}")
                
    # Final save to Parquet
    try:
        conn.execute(f"COPY company_info TO '{output_file}' (FORMAT PARQUET)")
        final_count = conn.execute("SELECT COUNT(*) FROM company_info").fetchone()[0]
        logger.info(f"Final dataset saved to {output_file} with {final_count} records")
    except Exception as e:
        logger.error(f"Failed to save final dataset: {e}")
    
    conn.close()
    
    logger.info("Scraping completed")
    logger.info(f"Total processed: {processed_count}")
    logger.info(f"Skipped (already exist): {skipped_count}")
    logger.info(f"Failed: {len(failed_companies)}, company names saved to {failed_names}")
    
    if failed_companies:
        failed_companies_df = pd.DataFrame(failed_companies, columns=['failed_company'])
        failed_companies_df.drop_duplicates(inplace=True)
        
        # Append to failed names Parquet file
        failed_path = Path(failed_names)
        if failed_path.exists():
            existing_failed = pd.read_parquet(failed_path)
            combined_failed = pd.concat([existing_failed, failed_companies_df], ignore_index=True)
            combined_failed.drop_duplicates(inplace=True)
            combined_failed.to_parquet(failed_path, index=False)
        else:
            failed_companies_df.to_parquet(failed_path, index=False)
        
        logger.info(f"Failed companies saved to {failed_names}")

def main():
    logger.info("Starting companies info querying")
    query_company_info(output_file)

if __name__ == "__main__":
    main()