# Bangumi Vector Recommendation System

基于向量嵌入的Bangumi话题推荐系统，使用PostgreSQL + pgvector实现高性能语义相似度搜索。

## 特性

- 🚀 **高性能**: 使用pgvector的HNSW索引，推荐响应时间 < 500ms
- 🧠 **语义理解**: 基于sentence-transformers的中文语义模型
- 🔒 **数据隔离**: 独立的向量表，不影响现有数据
- 📊 **易于维护**: 统一在PostgreSQL中管理，无需外部向量数据库
- 🔄 **增量更新**: 支持定时增量更新新话题

## 系统要求

- Python 3.9+
- PostgreSQL 12+ with pgvector extension
- 至少2GB内存（用于加载模型）

## 安装

### 1. 安装pgvector扩展

**Ubuntu/Debian:**
```bash
sudo apt install postgresql-15-pgvector
```

**从源码编译:**
```bash
git clone https://github.com/pgvector/pgvector.git
cd pgvector
make
sudo make install
```

### 2. 初始化数据库

```bash
psql -d bangumi_search -f init_db.sql
```

### 3. 安装Python依赖

```bash
cd bangumi_recommendation
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 4. 配置环境变量

```bash
cp .env.example .env
# 编辑.env文件，填入数据库密码等配置
```

## 使用

### 启动API服务

```bash
python recommendation_server.py
```

服务将在 http://localhost:12791 启动

API文档: http://localhost:12791/docs

### 初始化向量数据

首次运行需要为所有话题生成向量（可能需要较长时间）：

```bash
python update_vectors.py
```

查看进度：
```bash
python update_vectors.py --status
```

限制处理数量（测试用）：
```bash
python update_vectors.py --limit 1000
```

### 增量更新

设置定时任务每小时更新一次：

```bash
crontab -e
# 添加以下行：
0 * * * * /path/to/venv/bin/python /path/to/update_vectors.py >> /var/log/vector_update.log 2>&1
```

## API使用示例

### 获取推荐

```bash
curl http://localhost:12791/recommend/topics/123456
```

响应：
```json
{
  "topic_id": 123456,
  "recommendations": [
    {
      "id": 123457,
      "title": "相关话题标题",
      "similarity": 0.92,
      "url": "https://bgm.tv/group/topic/123457",
      "group_slug": "anime",
      "created_at": "2024-01-01T00:00:00"
    }
  ],
  "execution_time_ms": 45.2
}
```

### 健康检查

```bash
curl http://localhost:12791/health
```

## 用户脚本

将 `recommendation.user.js` 安装到浏览器扩展（如Tampermonkey），即可在Bangumi话题页面看到推荐板块。

## 性能优化

### 调整HNSW索引参数

```sql
-- 提高召回率（更慢但更准确）
SET hnsw.ef_search = 200;

-- 重建索引（数据量大时）
DROP INDEX topic_vectors_embedding_idx;
CREATE INDEX topic_vectors_embedding_idx 
ON topic_vectors 
USING hnsw (embedding vector_cosine_ops)
WITH (m = 32, ef_construction = 128);
```

### 数据库维护

```sql
-- 定期清理和分析
VACUUM ANALYZE topic_vectors;
```

## 监控

### 查看向量化进度

```sql
SELECT * FROM vectorization_stats;
```

### 查看未向量化的话题

```sql
SELECT * FROM topics_without_vectors LIMIT 10;
```

### 测试相似度搜索

```sql
SELECT 
    t.id,
    t.title,
    1 - (tv1.embedding <=> tv2.embedding) as similarity
FROM topic_vectors tv1, topic_vectors tv2
JOIN topics t ON tv2.topic_id = t.id
WHERE tv1.topic_id = 123456 AND tv2.topic_id != 123456
ORDER BY tv1.embedding <=> tv2.embedding
LIMIT 5;
```

## 故障排查

### pgvector扩展未安装

```
ERROR: extension "vector" is not available
```

解决：安装pgvector扩展（见上文安装步骤）

### 模型下载失败

```
ERROR: Failed to load embedding model
```

解决：
1. 检查网络连接
2. 手动下载模型到 `./models` 目录
3. 或使用国内镜像：`export HF_ENDPOINT=https://hf-mirror.com`

### 内存不足

```
ERROR: Out of memory
```

解决：
1. 减小 `BATCH_SIZE` 配置
2. 增加系统内存
3. 分批处理话题

## 架构说明

```
PostgreSQL Database
├── topics (现有表，只读)
├── users (现有表，只读)
├── groups (现有表，只读)
└── topic_vectors (新表，可写)
    ├── topic_id (主键)
    ├── embedding vector(384)
    ├── text_hash (内容哈希)
    └── HNSW索引
```

## 开发

### 运行测试

```bash
pytest tests/
```

### 代码检查

```bash
flake8 *.py
mypy *.py
```

## 许可证

MIT License

## 贡献

欢迎提交Issue和Pull Request！
