// PDF 附件视图使用本地 PDF.js，页码跳转和文内搜索沿用同一已打开的文档实例。
import * as pdfjs from './vendor/pdfjs/6.4.299/build/pdf.min.mjs';
import {EventBus, FindState, PDFFindController, PDFLinkService, PDFViewer} from './vendor/pdfjs/6.4.299/web/pdf_viewer.mjs';

const vendor = new URL('./vendor/pdfjs/6.4.299/', import.meta.url).href;
pdfjs.GlobalWorkerOptions.workerSrc = vendor + 'build/pdf.worker.min.mjs';
let stylesheet;

function loadStyles(document) {
  if (!stylesheet) {
    stylesheet = new Promise((resolve, reject) => {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = vendor + 'web/pdf_viewer.css';
      link.onload = resolve;
      link.onerror = () => {
        link.remove();
        reject(Error('PDF.js 样式读取失败'));
      };
      document.head.append(link);
    }).catch(error => {
      stylesheet = null;
      throw error;
    });
  }
  return stylesheet;
}

export async function mountPdfReader({host, name, loadOriginal, download, downloadStatus, signal}) {
  const document = host.ownerDocument;
  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const button = (label, action) => {
    const node = make('button', label, 'secondary');
    node.type = 'button';
    node.onclick = action;
    return node;
  };
  const lifetime = new AbortController();
  const active = () => !lifetime.signal.aborted;
  const thumbnailTasks = new Set();
  let loadingTask, viewer, thumbnailObserver, fitObserver;
  function dispose() {
    if (!active()) return;
    lifetime.abort();
    thumbnailObserver?.disconnect();
    fitObserver?.disconnect();
    for (const task of thumbnailTasks) task.cancel();
    viewer?.setDocument(null);
    loadingTask?.destroy().catch(() => {});
  }
  if (signal.aborted) return;
  signal.addEventListener('abort', dispose, {once: true, signal: lifetime.signal});

  try {
    const [, blob] = await Promise.all([loadStyles(document), loadOriginal()]);
    if (!active()) return;
    const bytes = await blob.arrayBuffer();
    if (!active()) return;
    loadingTask = pdfjs.getDocument({
      data: new Uint8Array(bytes),
      cMapUrl: vendor + 'cmaps/',
      cMapPacked: true,
      standardFontDataUrl: vendor + 'standard_fonts/',
      wasmUrl: vendor + 'wasm/',
      iccUrl: vendor + 'iccs/',
      isEvalSupported: false,
      enableXfa: false
    });
    const pdf = await loadingTask.promise;
    if (!active()) return;
    if (pdf.numPages < 1 || pdf.numPages > 10000) throw Error('PDF 页数超出允许范围');
    await pdf.getPage(1);
    if (!active()) return;

    const toolbar = make('div', undefined, 'source-pdfjs-toolbar');
    const pagination = make('form', undefined, 'source-pdfjs-group');
    const pageNumber = make('input');
    pageNumber.type = 'number';
    pageNumber.min = '1';
    pageNumber.max = String(pdf.numPages);
    pageNumber.value = '1';
    pageNumber.setAttribute('aria-label', 'PDF 页码');
    const previous = button('上一页', () => gotoPage(viewer.currentPageNumber - 1));
    const next = button('下一页', () => gotoPage(viewer.currentPageNumber + 1));
    previous.disabled = true;
    next.disabled = pdf.numPages === 1;
    pagination.append(previous, pageNumber, make('span', '/ ' + pdf.numPages), next);
    pagination.onsubmit = event => {event.preventDefault(); gotoPage(pageNumber.valueAsNumber);};
    pageNumber.onchange = () => gotoPage(pageNumber.valueAsNumber);

    const zoom = make('div', undefined, 'source-pdfjs-group');
    const scale = make('select');
    scale.setAttribute('aria-label', 'PDF 缩放');
    for (const [value, label] of [['page-width', '适合宽度'], ['page-fit', '适合整页'],
        ['0.75', '75%'], ['1', '100%'], ['1.25', '125%'], ['1.5', '150%'], ['2', '200%']]) {
      const option = make('option', label);
      option.value = value;
      scale.append(option);
    }
    scale.value = 'page-fit';
    scale.onchange = () => {if (viewer.pagesCount) viewer.currentScaleValue = scale.value;};
    const resize = factor => {
      if (!viewer.pagesCount) return;
      viewer.currentScaleValue = String(Math.min(4, Math.max(.25, Math.round(viewer.currentScale * factor * 100) / 100)));
    };
    const smaller = button('−', () => resize(1 / 1.2));
    const larger = button('+', () => resize(1.2));
    smaller.setAttribute('aria-label', '缩小 PDF');
    larger.setAttribute('aria-label', '放大 PDF');
    zoom.append(smaller, scale, larger);

    const search = make('form', undefined, 'source-pdfjs-group source-pdfjs-search');
    const query = make('input');
    query.type = 'search';
    query.placeholder = '搜索 PDF';
    query.setAttribute('aria-label', '搜索 PDF');
    const searchButton = make('button', '查找', 'secondary');
    searchButton.type = 'submit';
    const searchStatus = make('span');
    searchStatus.setAttribute('role', 'status');
    search.append(query, searchButton, searchStatus);
    let lastQuery = '';
    search.onsubmit = event => {
      event.preventDefault();
      const term = query.value.trim();
      eventBus.dispatch('find', {source: search, type: term && term === lastQuery ? 'again' : '',
        query: term, caseSensitive: false, entireWord: false, highlightAll: true,
        findPrevious: false, matchDiacritics: false});
      lastQuery = term;
      if (!term) searchStatus.textContent = '';
    };
    query.oninput = () => {if (!query.value && lastQuery) search.requestSubmit();};
    host.parentElement?.addEventListener('keydown', event => {
      if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'f') return;
      event.preventDefault();
      query.focus();
      query.select();
    }, {signal: lifetime.signal});

    const desk = make('div', undefined, 'source-pdfjs-desk');
    const thumbnails = make('nav', undefined, 'source-pdfjs-thumbnails');
    thumbnails.setAttribute('aria-label', 'PDF 页缩略图');
    thumbnails.hidden = true;
    const stack = make('div', undefined, 'source-pdfjs-stack');
    const scroll = make('div', undefined, 'source-pdfjs-scroll');
    scroll.setAttribute('role', 'region');
    scroll.setAttribute('aria-label', name);
    scroll.tabIndex = 0;
    const pages = make('div', undefined, 'pdfViewer');
    scroll.append(pages);
    stack.append(scroll);
    desk.append(thumbnails, stack);
    const thumbnailButton = button('缩略图', toggleThumbnails);
    thumbnailButton.setAttribute('aria-expanded', 'false');
    const renderStatus = make('p', undefined, 'source-pdfjs-status');
    renderStatus.hidden = true;
    renderStatus.setAttribute('role', 'status');
    download.classList.add('source-pdfjs-download');
    toolbar.append(thumbnailButton, pagination, zoom, search, download, downloadStatus);
    host.classList.add('source-pdf-attachment-live');
    host.replaceChildren(toolbar, renderStatus, desk);

    const eventBus = new EventBus();
    const linkService = new PDFLinkService({eventBus});
    const findController = new PDFFindController({eventBus, linkService});
    viewer = new PDFViewer({container: scroll, viewer: pages, eventBus, linkService, findController,
      annotationMode: pdfjs.AnnotationMode.DISABLE, enableAutoLinking: false, removePageBorders: true,
      imageResourcesPath: vendor + 'web/images/', abortSignal: lifetime.signal});
    fitObserver = new ResizeObserver(() => {
      const preset = viewer.currentScaleValue;
      if (active() && scroll.clientWidth && scroll.clientHeight && ['page-fit', 'page-width'].includes(preset)) {
        viewer.currentScaleValue = preset;
      }
    });
    fitObserver.observe(scroll);
    linkService.setViewer(viewer);
    const on = (name, callback) => eventBus.on(name, callback, {signal: lifetime.signal});
    on('pagesinit', () => {viewer.currentScaleValue = 'page-fit';});
    on('pagechanging', ({pageNumber: page}) => {
      pageNumber.value = String(page);
      previous.disabled = page <= 1;
      next.disabled = page >= pdf.numPages;
      highlightThumbnail(page);
    });
    on('scalechanging', ({scale: factor, presetValue}) => {
      const value = presetValue || String(Math.round(factor * 100) / 100);
      scale.querySelector('[data-custom-scale]')?.remove();
      if (!Array.from(scale.options).some(option => option.value === value)) {
        const option = make('option', Math.round(factor * 100) + '%');
        option.dataset.customScale = 'true';
        option.value = value;
        scale.append(option);
      }
      scale.value = value;
    });
    on('updatefindmatchescount', ({matchesCount}) => showMatchCount(matchesCount));
    on('updatefindcontrolstate', ({state, matchesCount}) => {
      if (!query.value.trim()) return;
      if (state === FindState.PENDING) searchStatus.textContent = '搜索中…';
      else if (state === FindState.NOT_FOUND) searchStatus.textContent = '无匹配';
      else showMatchCount(matchesCount);
    });
    on('pagerendered', ({error}) => {
      if (!error) return;
      renderStatus.textContent = '此页预览失败，可下载 PDF 原件查看。';
      renderStatus.hidden = false;
    });
    function showMatchCount(count) {
      if (count?.total > 0) searchStatus.textContent = count.current + ' / ' + count.total;
    }
    function gotoPage(requested) {
      if (viewer.pagesCount && Number.isInteger(requested)) {
        viewer.currentPageNumber = Math.max(1, Math.min(pdf.numPages, requested));
      }
      pageNumber.value = String(viewer.currentPageNumber);
    }

    const thumbnailButtons = new Map();
    let highlightedThumbnail;
    function highlightThumbnail(page) {
      highlightedThumbnail?.removeAttribute('aria-current');
      highlightedThumbnail = thumbnailButtons.get(page);
      highlightedThumbnail?.setAttribute('aria-current', 'page');
    }
    function toggleThumbnails() {
      thumbnails.hidden = !thumbnails.hidden;
      thumbnailButton.setAttribute('aria-expanded', String(!thumbnails.hidden));
      desk.classList.toggle('has-thumbnails', !thumbnails.hidden);
      if (thumbnails.hidden || thumbnailObserver) return;
      let queued = Promise.resolve();
      thumbnailObserver = new IntersectionObserver(items => {
        for (const entry of items) {
          if (!entry.isIntersecting) continue;
          thumbnailObserver.unobserve(entry.target);
          queued = queued.then(() => renderThumbnail(entry.target)).catch(() => {});
        }
      }, {root: thumbnails, rootMargin: '80px'});
      for (let page = 1; page <= pdf.numPages; page++) {
        const thumb = button(undefined, () => gotoPage(page));
        thumb.dataset.page = String(page);
        thumb.setAttribute('aria-label', '查看第 ' + page + ' 页缩略图');
        const image = make('span', undefined, 'source-pdfjs-thumbnail-image');
        image.setAttribute('aria-hidden', 'true');
        thumb.append(image, make('span', String(page), 'source-pdfjs-thumbnail-number'));
        thumbnailButtons.set(page, thumb);
        thumbnails.append(thumb);
        thumbnailObserver.observe(thumb);
      }
      highlightThumbnail(viewer.currentPageNumber);
    }
    async function renderThumbnail(button) {
      if (!active()) return;
      const page = await pdf.getPage(Number(button.dataset.page));
      if (!active()) return;
      const original = page.getViewport({scale: 1});
      const viewport = page.getViewport({scale: Math.min(80 / original.width, 105 / original.height)});
      const canvas = make('canvas');
      canvas.width = Math.ceil(viewport.width);
      canvas.height = Math.ceil(viewport.height);
      const task = page.render({canvas, viewport, annotationMode: pdfjs.AnnotationMode.DISABLE});
      thumbnailTasks.add(task);
      try {
        await task.promise;
        if (active()) button.querySelector('.source-pdfjs-thumbnail-image').append(canvas);
      }
      finally {thumbnailTasks.delete(task);}
    }

    viewer.setDocument(pdf);
    linkService.setDocument(pdf);
  } catch (error) {
    dispose();
    if (!signal.aborted) {
      host.classList.remove('source-pdf-attachment-live');
      throw error;
    }
  }
}
