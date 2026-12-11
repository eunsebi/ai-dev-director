// NAS 읽기 전용 콘솔: 맥 콘솔 화면을 그대로 쓰되 조회만 한다.
// - 화면 코드가 부르는 '/status' 같은 절대 경로를 관리 앱 대리 경로(…/console/) 아래로 돌린다
// - GET 말고는 보내지 않는다(조작은 관리 화면 /ops/apps-director 버튼)
(() => {
  const base = location.pathname.replace(/[^/]*$/, '');
  const fetchOriginal = window.fetch.bind(window);
  const refused = () => new Response(JSON.stringify({ error: '읽기 전용 콘솔입니다. 조작은 관리 화면 버튼으로 하세요.' }),
    { status: 403, headers: { 'Content-Type': 'application/json' } });
  window.fetch = (input, init = {}) => {
    const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') return Promise.resolve(refused());
    if (typeof input === 'string' && input.startsWith('/') && !input.startsWith('//')) input = base + input.slice(1);
    return fetchOriginal(input, init);
  };
  document.documentElement.classList.add('readonly');
  addEventListener('DOMContentLoaded', () => {
    const note = document.createElement('div');
    note.id = 'readonly-note';
    note.textContent = 'NAS Apps Director · 읽기 전용 콘솔 (미션이 끝나면 자동으로 닫힙니다 · 시작·재개는 관리 화면 버튼)';
    document.body.prepend(note);
    for (const id of ['top-project', 'btn-halt', 'btn-shutdown', 'chat-send', 'chat-text', 'tab-workshop', 'attention-go']) {
      const el = document.getElementById(id);
      if (el) { el.disabled = true; el.tabIndex = -1; }
    }
  });
})();
