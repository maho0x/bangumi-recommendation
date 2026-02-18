import os
import sys
import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

# Load env from .env file
load_dotenv('/mnt1/docker/bangumi_search/bangumi_recommendation/.env')

def get_db_connection():
    return psycopg2.connect(
        dbname=os.getenv('DB_NAME'),
        user=os.getenv('DB_USER'),
        password=os.getenv('DB_PASSWORD'),
        host=os.getenv('DB_HOST'),
        port=os.getenv('DB_PORT')
    )

def check_topic(topic_id):
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Check topics table
            cur.execute("SELECT id, title, updated_at FROM topics WHERE id = %s", (topic_id,))
            topic = cur.fetchone()
            
            if not topic:
                print(f"Topic {topic_id} NOT FOUND in 'topics' table.")
                return

            print(f"Topic {topic_id} found: {topic['title']} (Updated: {topic['updated_at']})")

            # Check topic_vectors table
            cur.execute("SELECT topic_id, updated_at FROM topic_vectors WHERE topic_id = %s", (topic_id,))
            vector = cur.fetchone()

            if vector:
                print(f"Vector for {topic_id} FOUND. (Updated: {vector['updated_at']})")
            else:
                print(f"Vector for {topic_id} NOT FOUND in 'topic_vectors'.")

    except Exception as e:
        print(f"Error: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    check_topic(451714)
