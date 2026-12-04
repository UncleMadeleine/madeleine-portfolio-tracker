export default function (component) {
  // 宽表统一改为外层原生横向滚动 (桌面与移动端同一套逻辑):
  // 不再让 Glide 表格内部横向滚动, 而是把表格撑到内容宽度, 交给外层容器
  // 做浏览器原生横向滚动。Glide 的表头画布与内容画布是两个独立 canvas,
  // 内部 scroll 事件与重绘不同步时会出现表头/内容错位 (触屏拖动、高刷屏
  // 更明显); 原生滚动移动的是整个表格元素, 两个画布始终一起走。
  //
  // 只在内容确实超出可视宽度时启用; 窗口变宽/列变少后自动还原。
  if (window.__fpWideGridReady) {
    if (window.__fpWideGridApply) { window.__fpWideGridApply(); }
    return window.__fpWideGridCleanup || function () {};
  }
  window.__fpWideGridReady = true;

  var CLASS = 'fp-grid-scroll';
  var timer = null;

  function ensureStyle() {
    if (document.getElementById('fp-wide-grid-style')) { return; }
    var style = document.createElement('style');
    style.id = 'fp-wide-grid-style';
    // 表格内部横向滚动条在加宽后不再有可滚动距离, 手势/滚轮必须冒泡到
    // 外层容器。全局主题给每个元素设了 overscroll-behavior-x: contain,
    // 它会拦住从表格子树向父级的横向滚动链; 这里只把滚动区子树放开,
    // 祖先仍是 contain, 因此滑到边界时不会触发浏览器前进/后退。
    style.textContent =
      '[data-testid="stDataFrame"] .dvn-scroller,' +
      '[data-testid="stDataEditor"] .dvn-scroller{' +
      'overscroll-behavior-x:auto !important;}' +
      '.' + CLASS + ',.' + CLASS + ' *{' +
      'overscroll-behavior-x:auto !important;}' +
      '.' + CLASS + '{overflow-x:auto;overflow-y:hidden;' +
      '-webkit-overflow-scrolling:touch;}' +
      // 让表格内部彻底不再是横向滚动容器, 滚轮/手势直接落到外层
      '.' + CLASS + ' .dvn-scroller{overflow-x:hidden !important;}';
    document.head.appendChild(style);
  }

  function reset(df) {
    var grid = df.querySelector('.stDataFrameGlideDataEditor');
    if (grid) {
      grid.style.maxWidth = '';
      grid.style.width = '';
    }
    df.style.width = '';
    df.style.maxWidth = '';
    var parent = df.parentElement;
    if (parent && parent.classList) { parent.classList.remove(CLASS); }
    delete df.dataset.fpWideGrid;
    delete df.dataset.fpWideGridWidth;
  }

  function gridContentWidth(grid) {
    var raw = grid.style.getPropertyValue('--wmyidgi-0');
    var width = parseFloat(raw);
    if (!isFinite(width) || width <= 0) {
      width = parseFloat(window.getComputedStyle(grid).width) || 0;
    }
    return width;
  }

  function applyTo(df) {
    var grid = df.querySelector('.stDataFrameGlideDataEditor');
    if (!grid) { return; }
    var parent = df.parentElement;
    if (!parent) { return; }

    var content = gridContentWidth(grid);
    var available = parent.clientWidth || 0;
    var widened = df.dataset.fpWideGrid === '1';

    // 表格能完整放下: 还原 Streamlit 默认布局 (表格内横向滚动)
    if (!content || content <= available + 2) {
      if (widened) { reset(df); }
      return;
    }
    // 内容宽度会随列宽测量更新; 变宽时同步一次 (只增不减, 避免抖动)
    if (widened) {
      var previous = parseFloat(df.dataset.fpWideGridWidth) || 0;
      if (content > previous + 4) {
        df.dataset.fpWideGridWidth = String(content);
        grid.style.maxWidth = 'none';
        grid.style.width = content + 'px';
        df.style.width = content + 'px';
      }
      return;
    }

    grid.style.maxWidth = 'none';
    grid.style.width = content + 'px';
    df.style.width = content + 'px';
    df.style.maxWidth = 'none';
    parent.classList.add(CLASS);
    df.dataset.fpWideGrid = '1';
    df.dataset.fpWideGridWidth = String(content);
  }

  function applyAll() {
    timer = null;
    if (!document.body) { return; }
    ensureStyle();
    var scope = document.getElementById('stMain') || document.body;
    var frames = scope.querySelectorAll(
      '[data-testid="stDataFrame"],[data-testid="stDataEditor"]'
    );
    for (var i = 0; i < frames.length; i++) { applyTo(frames[i]); }
  }

  function schedule() {
    if (timer !== null) { return; }
    window.setTimeout(function () {
      window.requestAnimationFrame(applyAll);
    }, 80);
    timer = 1;
  }

  window.addEventListener('resize', schedule);

  var observer = null;
  if (window.MutationObserver && document.body) {
    observer = new MutationObserver(schedule);
    observer.observe(document.body, { childList: true, subtree: true });
  }

  window.__fpWideGridApply = schedule;
  window.__fpWideGridCleanup = function () {
    if (observer) { observer.disconnect(); observer = null; }
    window.removeEventListener('resize', schedule);
    window.__fpWideGridApply = null;
    window.__fpWideGridReady = false;
  };

  schedule();
  return window.__fpWideGridCleanup;
}
