// ==UserScript==
// @name         话题推荐
// @version      1.0.0
// @author       Wataame
// @match        https://bgm.tv/group/topic/*
// @match        https://bangumi.tv/group/topic/*
// @match        https://chii.in/group/topic/*
// @grant        none
// ==/UserScript==

(function () {
    'use strict';

    const API_BASE = "https://bgm.ry.mk";
    const LIMIT = 5;

    function addStyle(css) {
        const style = document.createElement('style');
        style.textContent = css;
        document.head.appendChild(style);
    }

    function getTopicId() {
        const match = window.location.pathname.match(/\/group\/topic\/(\d+)/);
        return match ? parseInt(match[1]) : null;
    }

    function escapeHtml(text) {
        if (!text) return '';
        return text.replace(/[&<>"']/g, m => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;'
        })[m]);
    }

    async function fetchRecommendations(topicId, offset = 0) {
        const response = await fetch(`${API_BASE}/recommend/topics/${topicId}?limit=${LIMIT}&offset=${offset}`);
        if (response.status === 404) return null;
        if (!response.ok) throw new Error(`服务器错误 (${response.status})`);
        return await response.json();
    }

    let currentOffset = 0;

    function startSpinning() {
        document.getElementById('bgm-rec-icon').classList.add('bgm-rec-spinning');
    }

    function stopSpinning() {
        document.getElementById('bgm-rec-icon').classList.remove('bgm-rec-spinning');
    }

    function refreshRecommendations() {
        startSpinning();
        const container = document.getElementById('bgm-rec-list');
        container.style.opacity = '0.5';

        currentOffset += LIMIT;
        const topicId = getTopicId();

        fetchRecommendations(topicId, currentOffset)
            .then(data => {
                if (!data || !data.recommendations || data.recommendations.length === 0) {
                    currentOffset = 0;
                    return fetchRecommendations(topicId, 0);
                }
                return data;
            })
            .then(data => {
                renderItems(data);
                container.style.opacity = '1';
            })
            .catch(err => {
                console.error('[Bangumi Recommendation]', err);
                renderError(err.message);
                container.style.opacity = '1';
                currentOffset -= LIMIT;
            });
    }

    function createPanel() {
        const panel = document.createElement('div');
        panel.id = 'bgm-rec-module';
        panel.className = 'menu_inner';

        panel.innerHTML = `
            <div class="bgm-rec-header">
                <span class="bgm-rec-title">
                    <svg id="bgm-rec-icon" class="bgm-rec-spinning" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 1.66 24 24" fill="currentColor" class="icon icon-tabler icons-tabler-filled icon-tabler-circles"><path stroke="none" d="M0 0h24v24H0z" fill="none"/><path d="M6.5 12a5 5 0 1 1 -4.995 5.217l-.005 -.217l.005 -.217a5 5 0 0 1 4.995 -4.783z" /><path d="M17.5 12a5 5 0 1 1 -4.995 5.217l-.005 -.217l.005 -.217a5 5 0 0 1 4.995 -4.783z" /><path d="M12 2a5 5 0 1 1 -4.995 5.217l-.005 -.217l.005 -.217a5 5 0 0 1 4.995 -4.783z" /></svg>
                    相关
                </span>
            </div>
            <div id="bgm-rec-list" class="bgm-rec-content">
                <div class="bgm-rec-loading">
                    <span>寻找相关话题...</span>
                </div>
            </div>
        `;



        return panel;
    }

    function renderItems(data) {
        stopSpinning();

        const container = document.getElementById('bgm-rec-list');

        if (!data || !data.recommendations || data.recommendations.length === 0) {
            container.innerHTML = `<div class="bgm-rec-empty">暂无相关推荐</div>`;
            return;
        }

        const list = document.createElement('ul');
        list.className = 'bgm-rec-items';

        data.recommendations.forEach((item, index) => {
            const date = new Date(item.created_at).toISOString().split('T')[0];
            const li = document.createElement('li');
            li.className = 'bgm-rec-item';
            li.style.animationDelay = `${index * 50}ms`;

            li.innerHTML = `
                <a href="/user/${item.user_uid}" class="avatar-link" title="${escapeHtml(item.user_nickname)}">
                    <span class="avatarNeue avatarSize32" style="background-image: url('${item.user_avatar || '/img/no_icon_subject.png'}')"></span>
                </a>
                <div class="info">
                    <a href="${item.url}" class="title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</a>
                    <div class="meta">
                        <span class="date">${date}</span>
                        <span class="separator">·</span>
                        <span class="replies">${item.reply_count} 回复</span>
                    </div>
                </div>
            `;
            list.appendChild(li);
        });

        container.innerHTML = '';
        container.appendChild(list);

        const footer = document.createElement('div');
        footer.className = 'bgm-rec-footer';

        const refreshBtn = document.createElement('span');
        refreshBtn.className = 'bgm-rec-refresh-btn';
        refreshBtn.innerText = '换一批';
        refreshBtn.addEventListener('click', refreshRecommendations);

        footer.appendChild(refreshBtn);
        container.appendChild(footer);
    }

    function renderError(msg) {
        document.getElementById('bgm-rec-icon')?.classList.remove('bgm-rec-spinning');

        const container = document.getElementById('bgm-rec-list');
        container.innerHTML = `<div class="bgm-rec-error" title="${escapeHtml(msg)}">推荐加载失败</div>`;
    }

    const css = `:root{--rec-text:#333;--rec-text-sub:#aaa;--rec-border:rgba(0,0,0,0.05)}html[data-theme='dark']{--rec-text:#F0F0F0;--rec-text-sub:#AAAAAA;--rec-border:rgba(255,255,255,0.1)}.bgm-rec-header{padding-bottom:8px;margin-bottom:5px;border-bottom:1px solid var(--rec-border)}.bgm-rec-title{font-weight:bold;color:var(--primary-color);font-size:12px;display:flex;align-items:center;gap:6px}.bgm-rec-title svg{width:16px;height:16px}.bgm-rec-content{font-size:12px}.bgm-rec-items{list-style:none;padding:0;margin:0}.bgm-rec-item{display:flex;align-items:flex-start;padding:8px 0;border-bottom:1px dashed var(--rec-border);gap:10px;animation:bgm-rec-fade-in 0.3s ease-out backwards}.bgm-rec-item:last-child{border-bottom:none;padding-bottom:0}.bgm-rec-item .avatar-link{flex-shrink:0;margin-top:2px}.bgm-rec-item .info{flex:1;overflow:hidden;display:flex;flex-direction:column;gap:2px}.bgm-rec-item .title{color:var(--rec-text);text-decoration:none;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-all;font-size:12px;transition:color 0.2s ease}.bgm-rec-item .title:hover{color:var(--primary-color);text-decoration:underline}.bgm-rec-item .meta{color:var(--rec-text-sub);font-size:10px;display:flex;align-items:center}.bgm-rec-item .meta .separator{margin:0 4px;transform:scale(0.8)}.bgm-rec-item .replies{color:var(--rec-text-sub);text-decoration:none}.bgm-rec-loading{padding:15px 0;text-align:center;color:var(--rec-text-sub);display:flex;flex-direction:column;align-items:center;gap:5px;font-size:12px}.bgm-rec-spinning{animation:bgm-rec-spin 2s linear infinite}@keyframes bgm-rec-spin{to{transform:rotate(360deg)}}@keyframes bgm-rec-fade-in{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:translateY(0)}}.bgm-rec-footer{text-align:right;padding-top:6px;font-size:10px}.bgm-rec-refresh-btn{color:var(--rec-text-sub);cursor:pointer;transition:color 0.2s}.bgm-rec-refresh-btn:hover{color:var(--primary-color)}.bgm-rec-empty,.bgm-rec-error{padding:10px 0;text-align:center;color:var(--rec-text-sub);font-size:12px}.bgm-rec-error{color:#E74C3C;cursor:pointer}`;
    function init() {
        const topicId = getTopicId();
        if (!topicId) return;

        // Find sidebar (group/subject page vs normal page)
        const sidebar = document.getElementById('columnInSubjectB');

        if (sidebar) {
            addStyle(css);
            const panel = createPanel();
            sidebar.appendChild(panel);

            fetchRecommendations(topicId)
                .then(renderItems)
                .catch(err => {
                    renderError(err.message);
                });
        }
    }

    init();

})();