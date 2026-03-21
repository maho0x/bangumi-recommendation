# Bangumi 话题推荐系统

基于向量语义相似度的 Bangumi 话题推荐，使用 PostgreSQL + pgvector 实现 HNSW 近似最近邻搜索。嵌入向量由外部兼容 OpenAI 格式的 API 生成（如 SiliconFlow、OpenRouter），无需本地 GPU。

## 架构

```
Browser Userscript
    └── GET /recommend/topics/{id}
            └── recommendation_server.py (FastAPI)
                    ├── VectorEngine.search_similar()
                    │       └── PostgreSQL + pgvector
                    │           ├── Phase 1: ANN via binary_quantize + bit hamming
                    │           └── Phase 2: exact cosine rerank
                    └── (optional) Reranker API
```

**数据库表**（附加在现有库上，不影响原有数据）：

| 表 | 权限 | 用途 |
|---|---|---|
| `topics` | 只读 | 话题标题与内容 |
| `users` / `groups` / `replies` | 只读 | 作者、小组、回复数 |
| `topic_vectors` | 读写 | 嵌入向量（4096 维）与文本哈希 |

**HNSW 索引**：4096 维超出 pgvector halfvec 上限（4000），使用二进制量化近似：

```sql
CREATE INDEX USING hnsw ((binary_quantize(embedding)::bit(4096)) bit_hamming_ops)
WITH (m = 24, ef_construction = 200)
```

## 安装

### 前置条件

- Python 3.9+（共享 venv 位于 `/mnt1/docker/bangumi_search/venv/`）
- PostgreSQL 12+ 安装 pgvector 扩展
- 外部嵌入 API 账号（SiliconFlow 或兼容服务）

### 配置

复制并编辑环境变量文件：

```bash
cp .env.example .env
```

必填项：

```env
DB_PASSWORD=your_db_password

EMBEDDING_API_URL=https://api.siliconflow.cn/v1/embeddings
EMBEDDING_API_KEY=sk-...
EMBEDDING_MODEL=Qwen/Qwen3-Embedding-8B
```

可选项（回源、Reranker、缓存等详见 `config.py`）。

## 启动

**开发模式**：

```bash
python recommendation_server.py
```

**生产模式（PM2）**：

```bash
pm2 start ecosystem.config.js
pm2 logs bangumi-recommendation
```

服务默认监听 `http://localhost:12791`，API 文档见 `/docs`。

## 向量化

**增量更新**（只处理缺少向量的话题，适合日常/cron）：

```bash
python update_vectors.py
python update_vectors.py --status        # 查看进度
python update_vectors.py --limit 100     # 测试
```

**全量重建**（切换模型后使用，零宕机影子表策略）：

```bash
python rebuild_vectors.py --dry-run      # 估算 token 用量
python rebuild_vectors.py                # 重新编码所有话题
python rebuild_vectors.py --no-force     # 只补全缺失向量
```

> 切换模型时，修改 `.env` 中的 `MODEL_TAG` 即可自动使所有缓存向量失效。

## API 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/recommend/topics/{topic_id}` | 返回相似话题；若尚未向量化返回 202 + `pending: true` |
| `GET` | `/recommend/trending` | 热门话题（参与人数 × ln(回复数) × 时间衰减） |
| `GET` | `/search/topics?q=...` | 自由文本语义搜索 |
| `POST` | `/internal/vectorize?topic_id=N` | 手动触发向量化（需 `INTERNAL_API_TOKEN`） |
| `GET` | `/health` | 服务健康状态 + 已向量化话题数 |

## 用户脚本

将 `recommendation.user.js` 安装到 Tampermonkey，在 Bangumi 话题页自动展示推荐板块。

## 测试

```bash
pytest tests/
```

## 关键配置参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `TOP_K` | 5 | 返回推荐数量 |
| `HNSW_EF_SEARCH` | 100 | 搜索精度（越大越准但越慢） |
| `ANN_OVERSAMPLE_FACTOR` | 4 | ANN 超采样倍数 |
| `SAME_AUTHOR_BOOST` | 0.05 | 同作者相似度加成 |
| `RERANKER_ENABLED` | False | 启用外部 Reranker |
| `ENABLE_CACHE` | True | 启用内存 TTL 缓存 |
| `CACHE_TTL` | 3600s | 缓存时长 |
