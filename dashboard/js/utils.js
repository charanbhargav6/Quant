/**
 * CRAVE Quant Dashboard — Shared Frontend Utilities
 * Loaded before all page scripts and data providers.
 */
(function (global) {
  'use strict';

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function apiBase() {
    var b = (global.CRAVE_API_BASE || '').replace(/\/$/, '');
    if (b) return b;
    if (typeof location !== 'undefined' && location.protocol && location.protocol.startsWith('http')) {
      var port = parseInt(location.port || '80', 10);
      if (port === 9090 || port === 5500 || port === 3000 || port === 8080) {
        return location.protocol + '//' + location.hostname + ':8765';
      }
      return '';
    }
    return 'http://127.0.0.1:8765';
  }

  function apiUrl(path) {
    var p = String(path || '');
    if (/^https?:\/\//i.test(p)) return p;
    return apiBase() + (p.startsWith('/') ? p : '/' + p);
  }

  function apiHeaders(extra, jsonContentType) {
    var headers = {};
    if (jsonContentType !== false) {
      headers['Content-Type'] = 'application/json';
    }
    if (global.CRAVE_API_TOKEN) {
      headers['X-CRAVE-Token'] = global.CRAVE_API_TOKEN;
    }
    if (extra && typeof extra === 'object') {
      Object.assign(headers, extra);
    }
    return headers;
  }

  function councilBase() {
    var b = (global.CRAVE_COUNCIL_BASE || '').replace(/\/$/, '');
    if (b) return b;
    if (typeof location !== 'undefined' && location.protocol && location.protocol.startsWith('http')) {
      return location.protocol + '//' + (location.hostname || '127.0.0.1') + ':8766';
    }
    return 'http://127.0.0.1:8766';
  }

  global.escHtml = escHtml;
  global.apiBase = apiBase;
  global.apiUrl = apiUrl;
  global.apiHeaders = apiHeaders;
  global.councilBase = councilBase;
  global.CraveUtils = {
    escHtml: escHtml,
    apiBase: apiBase,
    apiUrl: apiUrl,
    apiHeaders: apiHeaders,
    councilBase: councilBase,
  };
})(typeof window !== 'undefined' ? window : globalThis);
