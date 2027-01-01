/* Accessible Modal & Drawer component (zero-dependency, strict CSP safe). */
(function (root) {
  'use strict';

  var FOCUSABLE_SELECTOR = [
    'a[href]',
    'area[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])'
  ].join(', ');

  var idCounter = 0;

  function isElementFocusable(el) {
    if (!el) return false;
    if (el.disabled) return false;
    if (typeof el.hasAttribute === 'function') {
      if (el.hasAttribute('hidden') || el.hasAttribute('disabled')) return false;
      if (el.getAttribute('aria-hidden') === 'true') return false;
      if (el.getAttribute('tabindex') === '-1') return false;
    }
    return true;
  }

  function getFocusableElements(container) {
    if (!container || typeof container.querySelectorAll !== 'function') {
      return [];
    }
    var list = container.querySelectorAll(FOCUSABLE_SELECTOR);
    return Array.prototype.slice.call(list).filter(isElementFocusable);
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
    if (node.textContent) {
      node.textContent = '';
    }
  }

  function createModalDrawer(options) {
    var opts = options || {};
    idCounter += 1;
    var dialogId = opts.id ? String(opts.id) : 'tm-dialog-' + idCounter;
    var titleId = dialogId + '-title';
    var variant = opts.variant === 'drawer' ? 'drawer' : 'modal';
    var onClose = typeof opts.onClose === 'function' ? opts.onClose : null;
    var closeLabel = opts.closeLabel ? String(opts.closeLabel) : 'Close dialog';
    var mountTarget = opts.mountTarget || (typeof document !== 'undefined' ? document.body : null);

    var backdrop = document.createElement('div');
    backdrop.setAttribute('id', dialogId + '-backdrop');
    backdrop.setAttribute('class', 'tm-backdrop tm-backdrop--' + variant);
    backdrop.setAttribute('data-tm-backdrop', 'true');
    backdrop.setAttribute('aria-hidden', 'true');
    backdrop.setAttribute('hidden', '');

    var dialog = document.createElement('div');
    dialog.setAttribute('id', dialogId);
    dialog.setAttribute('class', 'tm-dialog tm-' + variant);
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', titleId);
    dialog.setAttribute('aria-hidden', 'true');
    dialog.setAttribute('tabindex', '-1');

    var header = document.createElement('div');
    header.setAttribute('class', 'tm-header');

    var titleEl = document.createElement('h2');
    titleEl.setAttribute('id', titleId);
    titleEl.setAttribute('class', 'tm-title');
    titleEl.textContent = opts.title != null ? String(opts.title) : '';

    var closeBtn = document.createElement('button');
    closeBtn.setAttribute('type', 'button');
    closeBtn.setAttribute('class', 'tm-close');
    closeBtn.setAttribute('aria-label', closeLabel);
    closeBtn.textContent = '\u00d7';

    var bodyEl = document.createElement('div');
    bodyEl.setAttribute('class', 'tm-body');

    header.appendChild(titleEl);
    header.appendChild(closeBtn);
    dialog.appendChild(header);
    dialog.appendChild(bodyEl);
    backdrop.appendChild(dialog);

    if (mountTarget && typeof mountTarget.appendChild === 'function') {
      mountTarget.appendChild(backdrop);
    }

    var opened = false;
    var destroyed = false;
    var lastTrigger = null;
    var keydownAttached = false;

    function focusFirstElement() {
      var focusables = getFocusableElements(dialog);
      if (focusables.length > 0 && typeof focusables[0].focus === 'function') {
        focusables[0].focus();
      } else if (typeof dialog.focus === 'function') {
        dialog.focus();
      }
    }

    function handleKeydown(event) {
      if (!opened || destroyed || !event) return;

      var key = event.key;
      if (key === 'Escape' || key === 'Esc') {
        if (typeof event.preventDefault === 'function') {
          event.preventDefault();
        }
        close();
        return;
      }

      if (key === 'Tab') {
        var focusables = getFocusableElements(dialog);
        if (focusables.length === 0) {
          if (typeof event.preventDefault === 'function') {
            event.preventDefault();
          }
          if (typeof dialog.focus === 'function') {
            dialog.focus();
          }
          return;
        }

        var first = focusables[0];
        var last = focusables[focusables.length - 1];
        var active = document.activeElement;
        var activeIdx = focusables.indexOf(active);

        if (event.shiftKey) {
          if (active === first || activeIdx === -1) {
            if (typeof event.preventDefault === 'function') {
              event.preventDefault();
            }
            if (typeof last.focus === 'function') {
              last.focus();
            }
          }
        } else {
          if (active === last || activeIdx === -1) {
            if (typeof event.preventDefault === 'function') {
              event.preventDefault();
            }
            if (typeof first.focus === 'function') {
              first.focus();
            }
          }
        }
      }
    }

    function handleBackdropClick(event) {
      if (!opened || destroyed || !event) return;
      if (event.target === backdrop) {
        close();
      }
    }

    function handleCloseClick() {
      if (!opened || destroyed) return;
      close();
    }

    function attachKeydown() {
      if (!keydownAttached && typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
        document.addEventListener('keydown', handleKeydown);
        keydownAttached = true;
      }
    }

    function detachKeydown() {
      if (keydownAttached && typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
        document.removeEventListener('keydown', handleKeydown);
        keydownAttached = false;
      }
    }

    backdrop.addEventListener('click', handleBackdropClick);
    closeBtn.addEventListener('click', handleCloseClick);

    function open(triggerElement) {
      if (destroyed) return;
      if (triggerElement) {
        lastTrigger = triggerElement;
      } else if (!opened && typeof document !== 'undefined' && document.activeElement) {
        lastTrigger = document.activeElement;
      }

      if (!opened) {
        opened = true;
        backdrop.removeAttribute('hidden');
        backdrop.setAttribute('aria-hidden', 'false');
        dialog.setAttribute('aria-hidden', 'false');
        if (backdrop.classList && typeof backdrop.classList.add === 'function') {
          backdrop.classList.add('tm-open');
        }
        if (dialog.classList && typeof dialog.classList.add === 'function') {
          dialog.classList.add('tm-open');
        }
        attachKeydown();
      }

      focusFirstElement();
    }

    function close() {
      if (destroyed || !opened) return;
      opened = false;

      backdrop.setAttribute('aria-hidden', 'true');
      dialog.setAttribute('aria-hidden', 'true');
      backdrop.setAttribute('hidden', '');
      if (backdrop.classList && typeof backdrop.classList.remove === 'function') {
        backdrop.classList.remove('tm-open');
      }
      if (dialog.classList && typeof dialog.classList.remove === 'function') {
        dialog.classList.remove('tm-open');
      }

      detachKeydown();

      var triggerToRestore = lastTrigger;
      lastTrigger = null;
      if (triggerToRestore && typeof triggerToRestore.focus === 'function') {
        triggerToRestore.focus();
      }

      if (onClose) {
        onClose();
      }
    }

    function setTitle(text) {
      if (destroyed) return;
      titleEl.textContent = text == null ? '' : String(text);
    }

    function setBody(nodeOrText) {
      if (destroyed) return;
      clearChildren(bodyEl);
      if (nodeOrText == null) {
        return;
      }
      if (Array.isArray(nodeOrText)) {
        for (var i = 0; i < nodeOrText.length; i += 1) {
          var item = nodeOrText[i];
          if (item && typeof item === 'object' && typeof item.nodeType === 'number') {
            bodyEl.appendChild(item);
          } else if (item != null) {
            bodyEl.appendChild(document.createTextNode(String(item)));
          }
        }
        return;
      }
      if (typeof nodeOrText === 'object' && typeof nodeOrText.nodeType === 'number') {
        bodyEl.appendChild(nodeOrText);
        return;
      }
      bodyEl.textContent = String(nodeOrText);
    }

    function isOpen() {
      return opened;
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      opened = false;
      lastTrigger = null;

      detachKeydown();
      if (typeof backdrop.removeEventListener === 'function') {
        backdrop.removeEventListener('click', handleBackdropClick);
      }
      if (typeof closeBtn.removeEventListener === 'function') {
        closeBtn.removeEventListener('click', handleCloseClick);
      }
      if (backdrop.parentNode && typeof backdrop.parentNode.removeChild === 'function') {
        backdrop.parentNode.removeChild(backdrop);
      }
    }

    return {
      id: dialogId,
      variant: variant,
      element: dialog,
      backdrop: backdrop,
      header: header,
      titleElement: titleEl,
      bodyElement: bodyEl,
      closeButton: closeBtn,
      open: open,
      close: close,
      isOpen: isOpen,
      setTitle: setTitle,
      setBody: setBody,
      destroy: destroy
    };
  }

  var api = {
    createModalDrawer: createModalDrawer,
    FOCUSABLE_SELECTOR: FOCUSABLE_SELECTOR
  };

  if (typeof window !== 'undefined') {
    window.TrafficModalDrawer = api;
  } else if (root && typeof root === 'object') {
    root.TrafficModalDrawer = api;
  }

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this));
