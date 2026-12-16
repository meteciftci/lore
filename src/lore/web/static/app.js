/* Lore panel behavior allowed by the external-script CSP. */
(function () {
  var root = document.documentElement, KEY = 'lore-theme';
  function apply(v) {
    if (v === 'light' || v === 'dark') root.setAttribute('data-theme', v); else { v = 'system'; root.removeAttribute('data-theme'); }
    try { localStorage.setItem(KEY, v); } catch (e) {}
    var b = document.querySelectorAll('[data-theme-set]');
    for (var i = 0; i < b.length; i++) b[i].setAttribute('aria-pressed', String(b[i].getAttribute('data-theme-set') === v));
  }
  var q = /[?&]theme=(light|dark|system)/.exec(location.search), saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) {}
  apply(q ? q[1] : saved);
  document.addEventListener('DOMContentLoaded', function () {
    apply(root.getAttribute('data-theme') || 'system');
    if (matchMedia('(max-width: 860px)').matches) {
      var d = document.querySelectorAll('details.filters-m'); for (var i = 0; i < d.length; i++) d[i].removeAttribute('open');
    }
  });
  function menu(open) {
    document.body.classList.toggle('nav-open', open);
    var m = document.querySelector('[data-menu]'); if (m) m.setAttribute('aria-expanded', String(open));
  }
  document.addEventListener('click', function (e) {
    var t = e.target.closest('[data-theme-set]'); if (t) apply(t.getAttribute('data-theme-set'));
    if (e.target.closest('[data-menu]')) menu(!document.body.classList.contains('nav-open'));
    if (e.target.closest('.scrim')) menu(false);
  });
  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      var s = document.getElementById('q');
      if (s) { s.focus(); s.select(); } else location.href = 'arama.html';
    }
    if (e.key === 'Escape') menu(false);
  });

  function setupOtp() {
    var input = document.querySelector('[data-otp]');
    if (!input) return;
    var form = input.form;
    var display = form.querySelector('[data-otp-cells]');
    var cells = Array.from(display.children);
    var submit = form.querySelector('button[type="submit"]');

    function digits(value) { return value.replace(/[^0-9]/g, '').slice(0, cells.length); }
    function syncCode() {
      var value = digits(input.value);
      if (value !== input.value) {
        var cursor = digits(input.value.slice(0, input.selectionStart)).length;
        input.value = value;
        input.setSelectionRange(cursor, cursor);
      }
      var start = input.selectionStart, end = input.selectionEnd;
      cells.forEach(function (cell, index) {
        cell.textContent = value[index] || '';
        cell.classList.toggle('has-digit', index < value.length);
        cell.classList.toggle('is-active', start === end ?
          index === Math.min(start, cells.length - 1) : index >= start && index < end);
      });
      submit.disabled = value.length !== cells.length;
    }
    function syncOnEdit(e) {
      if (!e.isComposing) syncCode();
    }
    ['input', 'keyup'].forEach(function (event) {
      input.addEventListener(event, syncOnEdit);
    });
    ['compositionend', 'change', 'select', 'focus'].forEach(function (event) {
      input.addEventListener(event, syncCode);
    });
    input.addEventListener('click', function (e) {
      if (e.detail === 1) {
        var position = cells.findIndex(function (cell) {
          return cell.getBoundingClientRect().right >= e.clientX;
        });
        if (position !== -1) input.setSelectionRange(position, position + 1);
      }
      syncCode();
    });
    input.addEventListener('paste', function (e) {
      if (!e.clipboardData) return;
      var pasted = e.clipboardData.getData('text');
      var value = digits(pasted);
      e.preventDefault();
      if (value.length === cells.length) {
        input.value = value;
      } else if (value) {
        var start = input.selectionStart, end = input.selectionEnd;
        input.setRangeText(value.slice(0, cells.length - input.value.length + end - start), start, end, 'end');
      }
      syncCode();
    });
    syncCode();
    display.hidden = false;
    window.addEventListener('pageshow', syncCode);
  }
  document.addEventListener('DOMContentLoaded', setupOtp);

  function activateTab(list, tab) {
    var tabs = Array.from(list.querySelectorAll('[role="tab"]'));
    tabs.forEach(function (item) {
      var selected = item === tab;
      item.setAttribute('aria-selected', String(selected));
      item.tabIndex = selected ? 0 : -1;
      document.getElementById(item.getAttribute('aria-controls')).hidden = !selected;
    });
    var left = tab.offsetLeft, right = left + tab.offsetWidth;
    if (left < list.scrollLeft) list.scrollLeft = left;
    if (right > list.scrollLeft + list.clientWidth) list.scrollLeft = right - list.clientWidth;
  }
  function syncTabs() {
    document.querySelectorAll('[data-tablist]').forEach(function (list) {
      var tabs = Array.from(list.querySelectorAll('a[href^="#"]'));
      if (!list.hasAttribute('role')) {
        list.setAttribute('role', 'tablist');
        tabs.forEach(function (tab) {
          var panel = document.getElementById(tab.hash.slice(1));
          tab.setAttribute('role', 'tab');
          tab.setAttribute('aria-controls', panel.id);
          panel.setAttribute('role', 'tabpanel');
          panel.setAttribute('aria-labelledby', tab.id);
          panel.tabIndex = 0;
        });
      }
      var target = document.getElementById(location.hash.slice(1));
      var selected = tabs.find(function (tab) {
        return document.getElementById(tab.getAttribute('aria-controls')).contains(target);
      });
      activateTab(list, selected || tabs[0]);
    });
  }
  function selectTab(list, tab, replace) {
    if (location.hash !== tab.hash) {
      if (replace) history.replaceState(history.state, '', tab.hash);
      else history.pushState(history.state, '', tab.hash);
    }
    activateTab(list, tab);
  }
  document.addEventListener('DOMContentLoaded', syncTabs);
  document.addEventListener('htmx:afterSettle', syncTabs);
  window.addEventListener('hashchange', syncTabs);
  document.addEventListener('click', function (e) {
    var tab = e.target.closest('[data-tablist] [role="tab"]');
    if (!tab || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    e.preventDefault();
    selectTab(tab.closest('[data-tablist]'), tab, false);
  });
  document.addEventListener('keydown', function (e) {
    var tab = e.target.closest('[data-tablist] [role="tab"]');
    if (!tab) return;
    var list = tab.closest('[data-tablist]');
    var tabs = Array.from(list.querySelectorAll('[role="tab"]'));
    var index = tabs.indexOf(tab);
    switch (e.key) {
      case 'ArrowLeft': index = (index + tabs.length - 1) % tabs.length; break;
      case 'ArrowRight': index = (index + 1) % tabs.length; break;
      case 'Home': index = 0; break;
      case 'End': index = tabs.length - 1; break;
      case ' ': break;
      default: return;
    }
    e.preventDefault();
    selectTab(list, tabs[index], true);
    tabs[index].focus();
  });
  // The settings form validates all its fields, including those on another tab.
  document.addEventListener('invalid', function (e) {
    var panel = e.target.closest('[role="tabpanel"][hidden]');
    if (!panel) return;
    var tab = document.getElementById(panel.getAttribute('aria-labelledby'));
    selectTab(tab.closest('[data-tablist]'), tab, true);
  }, true);

  var dirtyEditor = null, dismissedToast = null;
  function syncBrowserZone() {
    var suggestion = document.querySelector('[data-time-zone-suggestion]');
    if (!suggestion || !window.Intl || !Intl.DateTimeFormat) return;
    var select = document.querySelector('[data-time-zone]');
    var zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    suggestion.hidden = !zone || select.value === zone ||
      !Array.from(select.options).some(function (option) { return option.value === zone; });
    if (!suggestion.hidden) {
      var button = suggestion.querySelector('[data-browser-zone]');
      button.dataset.browserZone = zone;
      button.querySelector('span').textContent = zone;
    }
  }
  function setupProjectComboboxes() {
    var template = document.getElementById('project-suggestions');
    if (!template || !template.content.firstElementChild) return;
    document.querySelectorAll('[data-project-combobox]').forEach(function (box) {
      var input = box.querySelector('input');
      if (input.hasAttribute('role')) return;
      var toggle = box.querySelector('button');
      var list = box.querySelector('[role="listbox"]');
      list.appendChild(template.content.cloneNode(true));
      var options = Array.from(list.children);
      var active = null;
      options.forEach(function (option, index) {
        option.id = list.id + '-' + index;
        option.setAttribute('aria-selected', 'false');
      });

      function highlight(option) {
        if (active) active.setAttribute('aria-selected', 'false');
        active = option;
        if (active) {
          active.setAttribute('aria-selected', 'true');
          input.setAttribute('aria-activedescendant', active.id);
          active.scrollIntoView({block: 'nearest'});
        } else {
          input.removeAttribute('aria-activedescendant');
        }
      }
      function expand(open) {
        list.hidden = !open;
        input.setAttribute('aria-expanded', String(open));
        toggle.setAttribute('aria-expanded', String(open));
        toggle.setAttribute('aria-label', open ? 'Proje önerilerini gizle' : 'Proje önerilerini göster');
      }
      function close() {
        highlight(null);
        expand(false);
      }
      function show(query) {
        highlight(null);
        var needle = query.trim().toLowerCase();
        options.forEach(function (option) {
          option.hidden = !option.textContent.toLowerCase().includes(needle);
        });
        expand(options.some(function (option) { return !option.hidden; }));
        list.scrollTop = 0;
      }
      function choose(option) {
        input.value = option.textContent;
        input.focus();
        close();
      }
      input.setAttribute('role', 'combobox');
      input.setAttribute('aria-autocomplete', 'list');
      input.setAttribute('aria-controls', list.id);
      expand(false);
      toggle.hidden = false;
      input.addEventListener('input', function () { show(input.value); });
      input.addEventListener('click', function () { if (list.hidden) show(''); });
      input.addEventListener('blur', close);
      box.addEventListener('mousedown', function (e) {
        if (e.target !== input) e.preventDefault();
      });
      toggle.addEventListener('click', function () {
        input.focus();
        if (list.hidden) show(''); else close();
      });
      list.addEventListener('click', function (e) {
        var option = e.target.closest('[role="option"]');
        if (option) choose(option);
      });
      input.addEventListener('keydown', function (e) {
        if (e.isComposing || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault();
          if (list.hidden) show('');
          var visible = options.filter(function (option) { return !option.hidden; });
          var index = visible.indexOf(active);
          if (e.key === 'ArrowDown') index = Math.min(index + 1, visible.length - 1);
          else index = index < 0 ? visible.length - 1 : Math.max(index - 1, 0);
          highlight(visible[index]);
        } else if (e.key === 'Enter' && active) {
          e.preventDefault();
          choose(active);
        } else if (e.key === 'Escape' && !list.hidden) {
          e.preventDefault();
          e.stopPropagation();
          close();
        }
      });
    });
  }
  function syncControls() {
    var editor = document.querySelector('[data-editor]');
    if (editor && editor.querySelector('[data-dirty]')) dirtyEditor = editor;
    var selectReview = document.querySelector('[data-select-review]');
    if (selectReview) selectReview.hidden = false;
    var phrase = document.querySelector('[data-confirm-phrase]');
    if (phrase) phrase.form.querySelector('button[type="submit"]').disabled =
      phrase.value !== phrase.dataset.confirmPhrase;
    var toast = document.querySelector('[data-toast]');
    if (toast && toast.dataset.toast === dismissedToast) toast.hidden = true;
    syncBrowserZone();
    setupProjectComboboxes();
  }
  document.addEventListener('DOMContentLoaded', syncControls);
  document.addEventListener('htmx:afterSettle', syncControls);
  document.addEventListener('change', function (e) {
    if (e.target.matches('[data-time-zone]')) syncBrowserZone();
  });
  document.addEventListener('input', function (e) {
    var editor = e.target.closest('[data-editor]');
    if (editor) {
      dirtyEditor = editor;
      editor.querySelector('[data-editor-status]').textContent =
        'Kaydedilmemiş değişiklik · rev ' + editor.elements.expected_revision.value.slice(0, 12);
    }
    if (e.target.matches('[data-confirm-phrase]')) syncControls();
  });
  window.addEventListener('beforeunload', function (e) {
    if (dirtyEditor && dirtyEditor.isConnected) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  document.addEventListener('submit', function (e) {
    var editor = e.target;
    if (!editor.matches('[data-editor]')) return;
    var form = new FormData(editor, e.submitter), size = 0;
    if (window.htmx) {
      form.forEach(function (value, name) {
        size += encodeURIComponent(name).length + encodeURIComponent(value).length + 2;
      });
      size -= 1;
    } else {
      var encoded = new URLSearchParams();
      form.forEach(function (value, name) {
        encoded.append(name, value.replace(/\r\n|\r|\n/g, '\r\n'));
      });
      size = encoded.toString().length;
    }
    if (size > Number(editor.dataset.formLimit)) {
      e.preventDefault();
      e.stopImmediatePropagation();
      dirtyEditor = editor;
      editor.querySelector('[data-editor-status]').textContent =
        'Taslak gönderilemeyecek kadar büyük. Metin düzenleyicide duruyor.';
      return;
    }
    if (!window.htmx) dirtyEditor = null;
  }, true);
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-discard]')) dirtyEditor = null;
    var zone = e.target.closest('[data-browser-zone]');
    if (zone && zone.dataset.browserZone) {
      var select = document.querySelector('[data-time-zone]');
      select.value = zone.dataset.browserZone;
      select.focus();
      syncBrowserZone();
    }
    if (e.target.closest('[data-select-review]')) {
      document.querySelectorAll('[data-review-choice]').forEach(function (checkbox) {
        checkbox.checked = true;
      });
    }
    var dismiss = e.target.closest('[data-dismiss-toast]');
    if (dismiss) {
      var toast = dismiss.closest('[data-toast]');
      dismissedToast = toast.dataset.toast;
      toast.hidden = true;
    }
    var preset = e.target.closest('[data-budget]');
    if (preset) {
      e.preventDefault();
      preset.closest('form').elements.budget.value = preset.dataset.budget;
      preset.parentNode.querySelectorAll('[data-budget]').forEach(function (item) {
        item.setAttribute('aria-current', String(item === preset));
      });
    }
  });
  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      var editor = document.querySelector('[data-editor]');
      var submit = editor && editor.querySelector('[data-save-note]');
      if (submit) {
        e.preventDefault();
        editor.requestSubmit(submit);
      }
    }
  });
  document.addEventListener('htmx:beforeSwap', function (e) {
    if ([409, 422, 429].includes(e.detail.xhr.status) &&
        ['editor-form', 'action-error', 'folder-actions', 'main'].includes(e.detail.target.id)) {
      e.detail.shouldSwap = true;
      e.detail.isError = false;
    }
  });
  document.addEventListener('htmx:beforeOnLoad', function (e) {
    var request = e.detail;
    if (request.elt.matches('[data-editor]') && request.xhr.getResponseHeader('HX-Redirect')) {
      dirtyEditor = null;
    }
    if (request.elt.matches('[data-close-dialog]') && request.xhr.status === 200 &&
        document.querySelector('.modal:target')) {
      history.replaceState(null, '', location.pathname + location.search);
    }
  });
  window.addEventListener('pagehide', function () {
    document.querySelectorAll('[data-new-token]').forEach(function (value) {
      value.closest('.banner').remove();
    });
  });
})();
