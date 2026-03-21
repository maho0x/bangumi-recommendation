import logging
from datetime import datetime, timedelta
from typing import List, Dict, Any

logger = logging.getLogger(__name__)

def get_hot_topics(cursor, settings, limit: int = 10, offset: int = 0, group_slug: str = None) -> List[Dict[str, Any]]:
    """
    Fetch the most active recent topics directly from the database.
    Trending score = unique_participants * ln(1 + reply_count), which rewards
    broad engagement and penalizes topics dominated by a single or few users.
    Supports pagination via limits and offsets. Optionally filter by a specific group_slug.
    """
    cutoff_ts = int((datetime.now() - timedelta(days=settings.TRENDING_DAYS)).timestamp())

    query = """
        SELECT
            t.id,
            t.title,
            t.group_slug,
            t.created_at,
            t.reply_count,
            g.title as group_name,
            u.username as user_username,
            u.nickname as user_nickname,
            u.avatar_url as user_avatar,
            COALESCE(r.unique_participants, 0) as unique_participants,
            COALESCE(r.unique_participants, 0)
                * LN(1 + COALESCE(t.reply_count, 0))
                * EXP(-0.5 * (EXTRACT(EPOCH FROM NOW()) - t.created_at) / 86400.0)
                as trending_score
        FROM topics t
        LEFT JOIN groups g ON t.group_slug = g.slug
        LEFT JOIN users u ON t.creator_uid = u.uid
        LEFT JOIN (
            SELECT topic_id, COUNT(DISTINCT creator_uid) AS unique_participants
            FROM replies
            WHERE state = 0
              AND created_at >= %s
            GROUP BY topic_id
        ) r ON t.id = r.topic_id
        WHERE t.created_at >= %s
            AND t.display = 1
            AND t.state = 0
    """
    # use int timestamp to match database which stores unix integer in created_at
    # cutoff appears twice: once for the replies subquery, once for the outer WHERE
    params = [cutoff_ts, cutoff_ts]

    if group_slug:
        query += " AND t.group_slug = %s"
        params.append(group_slug)

    query += " ORDER BY trending_score DESC, t.reply_count DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])

    cursor.execute(query, tuple(params))
    rows = cursor.fetchall()
    
    trends = []
    for row in rows:
        trends.append({
            "topic": {
                "id": row["id"],
                "title": row["title"],
                "similarity": 1.0,
                "url": f"/group/topic/{row['id']}",
                "group_slug": row["group_slug"],
                "created_at": row["created_at"],
                "reply_count": row["reply_count"] or 0,
                "unique_participants": row["unique_participants"] or 0,
                "group_name": row["group_name"] or row["group_slug"],
                "user_username": row["user_username"] or "unknown",
                "user_nickname": row["user_nickname"] or "Unknown",
                "user_avatar": row["user_avatar"] or "",
            }
        })
        
    return trends
