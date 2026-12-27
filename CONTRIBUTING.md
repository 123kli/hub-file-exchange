# 参与贡献 / Contributing

感谢你愿意参与 Hub 文件交换项目的开发！本项目欢迎任何形式的贡献：提交 Bug、改进文档、修复代码、新增功能。

## 快速上手

```bash
git clone https://github.com/<your-org>/hub-file-exchange.git
cd hub-file-exchange

bash install.sh            # 建 .venv + 装依赖 + 初始化目录与 .env
bash hub-site/start.sh 8080  # 仅启动网站（开发推荐，不依赖番茄下载器）

# 健康检查
curl http://127.0.0.1:8080/api/health
```

> 更多部署细节见根目录 [DEPLOY.md](./DEPLOY.md) 与 [README.md](./README.md)。

## 目录结构速览

| 路径 | 说明 |
|------|------|
| `hub-site/backend/` | FastAPI 后端（`main.py` 主路由、`rdm_api.py` 远程下载、`web_crawler.py` 爬虫等） |
| `hub-site/frontend/` | 纯静态前端（`index.html`、`js/`、`css/`、`assets/vendor/`） |
| `hub-site/requirements.txt` | Python 依赖清单 |
| `scripts/` | 数据迁移脚本（`export-data.sh` / `import-data.sh`） |

## 开发约定

- **分支策略**：`main` 保持可运行；功能开发从 `main` 拉新分支，完成后提 PR。
- **提交信息**：推荐 [Conventional Commits](https://www.conventionalcommits.org/) 风格，如 `feat: 新增 xxx`、`fix: 修复 xxx`。
- **代码风格**：Python 遵循 PEP 8；前端保持无框架依赖的纯 HTML/CSS/JS 约定。
- **依赖变更**：新增 Python 依赖请同步更新 `hub-site/requirements.txt` 并注明版本下限。

## 提交流程

1. Fork 本仓库并 clone 到本地。
2. 创建特性分支：`git checkout -b feat/my-feature`。
3. 本地测试通过后提交并 push。
4. 在 GitHub 发起 Pull Request，描述改动内容与动机。

## 注意事项

- 本项目包含网络爬虫、远程下载等模块，请在**遵守当地法律法规与目标站点服务条款**的前提下开发与使用。
- 请勿将 `.env`、`data.db`、`uploads/` 等运行时数据提交到仓库（已在 `.gitignore` 中排除）。
