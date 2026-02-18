# Getting Started - Bangumi推荐系统快速上手

## 🎯 5分钟快速开始

### 前置要求

1. **PostgreSQL 12+** 已安装并运行
2. **Python 3.9+** 已安装
3. **pgvector扩展** 已安装（见下文）

### 步骤1: 安装pgvector扩展

```bash
# Ubuntu/Debian
sudo apt install postgresql-15-pgvector

# 或从源码编译
git clone https://github.com/pgvector/pgvector.git
cd pgvector
make
sudo make install
```

### 步骤2: 克隆并进入项目目录

```bash
cd bangumi_recommendation
```

### 步骤3: 配置环境

```bash
# 复制配置模板
cp .env.example .env

# 编辑.env文件，设置数据库密码
nano .env  # 或使用你喜欢的编辑器
```

**必须设置的配置项**:
```env
DB_PASSWORD=your_actual_password_here
```

### 步骤4: 运行自动化设置脚本

```bash
./quick_start.sh
```

这个脚本会：
- ✅ 创建Python虚拟环境
- ✅ 安装所有依赖
- ✅ 检查数据库连接
- ✅ 验证pgvector扩展
- ✅ 初始化数据库表
- ✅ 显示向量化状态

### 步骤5: 初始化向量数据

```bash
# 激活虚拟环境
source venv/bin/activate

# 先测试少量数据（推荐）
python update_vectors.py --limit 100

# 或者向量化所有话题（可能需要较长时间）
python update_vectors.py
```

### 步骤6: 启动API服务

```bash
python recommendation_server.py
```

服务启动后，你会看到：
```
✅ Service started successfully
📡 API available at http://0.0.0.0:12791
📚 Docs available at http://0.0.0.0:12791/docs
```

### 步骤7: 测试API

打开新终端，测试API：

```bash
# 健康检查
curl http://localhost:12791/health

# 获取推荐（替换123456为实际的话题ID）
curl http://localhost:12791/recommend/topics/123456
```

### 步骤8: 安装用户脚本

1. 安装浏览器扩展（Tampermonkey或Violentmonkey）
2. 打开 `recommendation.user.js`
3. 修改第11行的API地址为你的服务器地址：
   ```javascript
   const API_BASE = "http://localhost:12791";  // 改为你的地址
   ```
4. 在Tampermonkey中创建新脚本，粘贴内容
5. 访问任意Bangumi话题页面，查看推荐效果

## 🔧 故障排查

### 问题1: pgvector扩展未安装

**错误信息**:
```
ERROR: extension "vector" is not available
```

**解决方案**:
```bash
# 安装扩展
sudo apt install postgresql-15-pgvector

# 在数据库中启用
psql -d bangumi_search -c "CREATE EXTENSION vector;"
```

### 问题2: 数据库连接失败

**错误信息**:
```
❌ Database connection failed
```

**解决方案**:
1. 检查PostgreSQL是否运行: `sudo systemctl status postgresql`
2. 检查.env中的数据库配置
3. 确认数据库用户有权限访问

### 问题3: 模型下载慢

**症状**: 首次运行时卡在"Loading model"

**解决方案**:
```bash
# 使用国内镜像
export HF_ENDPOINT=https://hf-mirror.com
python recommendation_server.py
```

### 问题4: 内存不足

**错误信息**:
```
ERROR: Out of memory
```

**解决方案**:
在.env中减小批处理大小：
```env
BATCH_SIZE=16  # 默认是32
```

## 📊 验证安装

运行安装测试脚本：

```bash
python test_installation.py
```

应该看到：
```
✅ All tests passed! System is ready.
```

## 🚀 生产部署

### 使用systemd管理服务

创建服务文件 `/etc/systemd/system/bangumi-recommendation.service`:

```ini
[Unit]
Description=Bangumi Recommendation Service
After=network.target postgresql.service

[Service]
Type=simple
User=your_user
WorkingDirectory=/path/to/bangumi_recommendation
Environment="PATH=/path/to/bangumi_recommendation/venv/bin"
ExecStart=/path/to/bangumi_recommendation/venv/bin/python recommendation_server.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

启动服务：
```bash
sudo systemctl daemon-reload
sudo systemctl enable bangumi-recommendation
sudo systemctl start bangumi-recommendation
sudo systemctl status bangumi-recommendation
```

### 配置Nginx反向代理

在Nginx配置中添加：

```nginx
location /recommend/ {
    proxy_pass http://127.0.0.1:12791/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    add_header Access-Control-Allow-Origin *;
}
```

### 设置定时更新

```bash
crontab -e

# 每小时更新一次向量
0 * * * * /path/to/venv/bin/python /path/to/update_vectors.py >> /var/log/vector_update.log 2>&1
```

## 📈 性能优化

### 1. 调整HNSW索引参数

```sql
-- 提高查询召回率（更慢但更准确）
SET hnsw.ef_search = 200;

-- 重建索引（数据量大时）
DROP INDEX topic_vectors_embedding_idx;
CREATE INDEX topic_vectors_embedding_idx 
ON topic_vectors 
USING hnsw (embedding vector_cosine_ops)
WITH (m = 32, ef_construction = 128);
```

### 2. 启用连接池

在.env中调整：
```env
DB_MIN_CONNECTIONS=10
DB_MAX_CONNECTIONS=50
```

### 3. 批量处理优化

```env
BATCH_SIZE=64  # 如果内存充足，可以增大
```

## 🎓 下一步

- 📖 阅读 [README.md](README.md) 了解详细功能
- 🔍 查看 [API文档](http://localhost:12791/docs)
- 📊 监控 [向量化进度](http://localhost:12791/health)
- 🧪 运行测试: `pytest tests/`

## 💡 提示

- 首次向量化可能需要较长时间，建议先用 `--limit` 测试
- 推荐响应时间应该 < 500ms，如果太慢检查索引是否创建
- 定期运行 `VACUUM ANALYZE topic_vectors` 优化性能
- 查看日志了解系统状态

## 🆘 获取帮助

遇到问题？
1. 查看 [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)
2. 运行 `python test_installation.py` 诊断
3. 检查日志文件
4. 提交Issue

祝使用愉快！🎉
