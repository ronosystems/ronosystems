/**
 * RonoSystems — Shared Offline Receipt Builder
 */

(function () {
    'use strict';

    window.POS_RECEIPT_SETTINGS = window.POS_RECEIPT_SETTINGS || null;
    if (typeof window.POS_ENABLE_TAX === 'undefined')   window.POS_ENABLE_TAX = false;
    if (typeof window.POS_TAX_RATE === 'undefined')     window.POS_TAX_RATE = 0;
    if (typeof window.PAYMENT_LABELS === 'undefined') {
        window.PAYMENT_LABELS = {
            cash:   'CASH',
            mpesa:  'M-PESA',
            bank:   'DEBIT CARD',
            points: 'POINTS'
        };
    }

    function _esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
            return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c];
        });
    }
    function _fmt(n) { return Number(n || 0).toFixed(0); }

    async function _resolveSettings() {
        var S = (typeof window.POS_RECEIPT_SETTINGS !== 'undefined' && window.POS_RECEIPT_SETTINGS) || null;
        if (!S && window.OfflineOutbox && typeof window.OfflineOutbox.getCachedReceiptSettings === 'function') {
            try { S = await window.OfflineOutbox.getCachedReceiptSettings(); } catch (e) { S = null; }
        }
        return S || {};
    }

    async function buildOfflineReceiptHTML(offlineMeta, saleData, cartSnapshot) {
        var S = await _resolveSettings();

        var branchName = saleData.branch_name || 'Main';
        if (!saleData.branch_name) {
            var branchEl = document.getElementById('branchSelect');
            if (branchEl) {
                if (branchEl.tagName === 'SELECT') {
                    var opt = branchEl.options[branchEl.selectedIndex];
                    branchName = opt ? opt.textContent.replace(/\s*\(.*\)$/, '').trim() : 'Main';
                } else {
                    var visible = branchEl.previousElementSibling;
                    branchName = (visible && visible.value) ? visible.value : 'Assigned Branch';
                }
            }
        }

        var now          = new Date();
        var dateStr      = now.toLocaleDateString('en-GB');
        var timeStr      = now.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
        var stampDateStr = now.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' });

        var subtotal = 0;
        (cartSnapshot || []).forEach(function (item) {
            var lineTotal = (item.price || 0) * (item.quantity || 1);
            var discount = 0;
            if (item.discountPct) discount = lineTotal * item.discountPct / 100;
            else if (item.discountAmt) discount = item.discountAmt * item.quantity;
            subtotal += Math.max(0, lineTotal - discount);
        });
        var rate       = (window.POS_ENABLE_TAX && window.POS_TAX_RATE > 0) ? window.POS_TAX_RATE : 0;
        var taxTotal   = rate > 0 ? subtotal * rate / (100 + rate) : 0;
        var grandTotal = subtotal;

        var show = function (key, html) { return S[key] ? html : ''; };
        var paymentLabel = (
            window.PAYMENT_LABELS[saleData.payment_method] || saleData.payment_method || ''
        ).toUpperCase();

        var itemsHtml = (cartSnapshot || []).map(function (item, i) {
            var lineTotal = (item.price || 0) * (item.quantity || 1);
            var discount = 0;
            if (item.discountPct) discount = lineTotal * item.discountPct / 100;
            else if (item.discountAmt) discount = item.discountAmt * item.quantity;
            var net = Math.max(0, lineTotal - discount);
            var unitLine = item.unit
                ? '<div class="item-identifier">IMEI/SN: ' + _esc(item.unit) + '</div>'
                : '';
            return '' +
                '<div class="etr-item">' +
                    '<div class="item-row">' +
                        '<span class="col-no">' + (i + 1) + '.</span>' +
                        '<span class="col-description">' + _esc(item.name || item.product_code) + '</span>' +
                        '<span class="col-qty">' + (item.quantity || 1) + '</span>' +
                        '<span class="col-unit">KSh ' + _fmt(item.price) + '</span>' +
                        '<span class="col-total">KSh ' + _fmt(net) + '</span>' +
                        '<span class="col-gap"></span>' +
                    '</div>' +
                    unitLine +
                '</div>';
        }).join('');

        var stampSvg = function (mainText, subText) {
            var dateLine = S.stamp_show_date
                ? '<text x="150" y="185" text-anchor="middle" class="stamp-date">' + _esc(stampDateStr) + '</text>'
                : '';
            return '' +
                '<svg viewBox="0 0 300 300" xmlns="http://www.w3.org/2000/svg">' +
                    '<circle cx="150" cy="150" r="125" fill="none" stroke="currentColor" stroke-width="6"/>' +
                    '<circle cx="150" cy="150" r="95" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="6 4"/>' +
                    '<text x="150" y="140" text-anchor="middle" class="stamp-main">' + mainText + '</text>' +
                    '<text x="150" y="165" text-anchor="middle" class="stamp-sub">' + _esc(subText) + '</text>' +
                    dateLine +
                '</svg>';
        };
        var watermarkStampHtml = (S.show_payment_stamp && S.stamp_style === 'watermark')
            ? '<div class="payment-stamp-wrap is-watermark"><div class="payment-stamp stamp-paid">' + stampSvg('PAID', paymentLabel) + '</div></div>'
            : '';
        var inlineStampHtml = (S.show_payment_stamp && S.stamp_style !== 'watermark')
            ? '<div class="payment-stamp-wrap"><div class="payment-stamp stamp-paid">' + stampSvg('PAID', paymentLabel) + '</div></div>'
            : '';

        var logoHtml = S.logo_url
            ? '<img src="' + _esc(S.logo_url) + '" alt="" class="etr-logo">'
            : '<span class="etr-logo-fallback">🚀</span>';

        return '<!DOCTYPE html>' +
'<html>' +
'<head>' +
'<meta charset="utf-8">' +
'<title>Receipt ' + _esc(offlineMeta.local_receipt_number) + '</title>' +
'<style>' +
'    @page { size: ' + (S.receipt_width || 80) + 'mm auto; margin: 0; }' +
'    html, body { width: ' + (S.receipt_width || 80) + 'mm; margin: 0 auto; padding: 0; background:#fff; color:#000; font-family:"Courier New",monospace; font-size:' + (S.receipt_font_size || 14) + 'px; line-height:1.45; }' +
'    .receipt-wrapper { padding: 6px; }' +
'    .receipt-container { position: relative; overflow: hidden; padding: 4px; }' +
'    .etr-receipt { position: relative; }' +
'    .etr-header { text-align:center; border-bottom:2px dashed #000; padding-bottom:8px; margin-bottom:8px; }' +
'    .etr-header .etr-receipt-header-text { display:block; margin:0 0 6px; font-size:12px; font-style:italic; }' +
'    .etr-header .etr-logo { display:block; margin:0 auto 8px; max-width:80px; max-height:80px; padding:2px; border:1px solid #000; background:#fff; object-fit:contain; }' +
'    .etr-header .etr-logo-fallback { display:block; margin:0 auto 8px; font-size:26px; line-height:1; }' +
'    .etr-header .etr-company { display:block; margin:0 0 4px; font-size:15px; font-weight:700; letter-spacing:1px; text-transform:uppercase; }' +
'    .etr-header .etr-details { display:block; margin:0; font-size:11px; line-height:1.4; word-break:break-word; }' +
'    .etr-header .etr-details.etr-location { display:block; font-weight:600; text-transform:uppercase; letter-spacing:0.3px; }' +
'    .etr-header .etr-title { display:inline-block; margin:8px auto 0; padding:1px 10px; font-size:12px; font-weight:700; letter-spacing:2px; text-transform:uppercase; border-top:1px solid #000; border-bottom:1px solid #000; }' +
'    .etr-receipt-info { position:relative; display:grid; grid-template-columns:1fr 1fr; gap:4px 12px; border-top:1px solid #000; border-bottom:1px solid #000; padding:6px 0; margin:6px 0; font-size:11px; }' +
'    .etr-info-cell { display:flex; flex-direction:column; }' +
'    .etr-info-cell.etr-align-left  { text-align:left; align-items:flex-start; }' +
'    .etr-info-cell.etr-align-right { text-align:right; align-items:flex-end; }' +
'    .etr-info-label { font-size:9px; text-transform:uppercase; letter-spacing:0.3px; }' +
'    .etr-info-value { font-weight:600; font-size:11px; }' +
'    .etr-customer-section { border-bottom:1px solid #000; padding:6px 0; margin-bottom:6px; }' +
'    .etr-customer-title { font-weight:700; font-size:11px; text-transform:uppercase; letter-spacing:0.5px; margin-bottom:2px; }' +
'    .etr-customer-row { display:flex; justify-content:space-between; padding:1px 0; font-size:11px; }' +
'    .etr-customer-row .clabel { color:#000; }' +
'    .etr-customer-row .cvalue { font-weight:600; text-align:right; }' +
'    .etr-items { border-bottom:2px dashed #000; padding-bottom:6px; margin-bottom:6px; }' +
'    .item-header, .etr-item .item-row { display:grid; grid-template-columns:5% 36% 5% 25% 25% 4%; gap:3px; align-items:center; padding:2px 0; }' +
'    .item-header { font-weight:700; border-bottom:1px solid #000; padding-bottom:3px; margin-bottom:3px; font-size:10px; text-transform:uppercase; letter-spacing:0.2px; }' +
'    .item-header .col-no, .item-header .col-description { text-align:left; }' +
'    .item-header .col-qty { text-align:center; }' +
'    .item-header .col-unit, .item-header .col-total { text-align:right; }' +
'    .etr-item { font-size:11px; border-bottom:1px dotted #ccc; padding:2px 0; }' +
'    .etr-item:last-child { border-bottom:none; }' +
'    .etr-item .col-no, .etr-item .col-description { text-align:left; }' +
'    .etr-item .col-description { word-break:break-word; }' +
'    .etr-item .col-qty { text-align:center; }' +
'    .etr-item .col-unit { text-align:right; }' +
'    .etr-item .col-total { text-align:right; font-weight:600; }' +
'    .etr-item .item-identifier { font-size:10px; color:#555; padding-left:8px; margin-top:1px; }' +
'    .etr-item-empty { text-align:center; padding:6px; font-style:italic; color:#666; font-size:11px; }' +
'    .etr-totals { border-top:2px solid #000; padding-top:4px; margin-top:4px; }' +
'    .etr-total-row { display:flex; justify-content:space-between; align-items:center; padding:1px 0; font-size:12px; }' +
'    .etr-total-row .label { font-weight:500; }' +
'    .etr-total-row .value { font-weight:600; text-align:right; }' +
'    .etr-total-row.vat-included { font-size:11px; }' +
'    .etr-total-row.vat-included .label, .etr-total-row.vat-included .value { color:#555; font-weight:500; }' +
'    .etr-total-row.grand-total { border-top:2px solid #000; padding-top:4px; margin-top:3px; font-size:14px; }' +
'    .etr-total-row.grand-total .label, .etr-total-row.grand-total .value { font-weight:700; }' +
'    .payment-stamp-wrap { display:flex; justify-content:center; align-items:center; margin:10px 0 4px; pointer-events:none; position:relative; z-index:2; }' +
'    .payment-stamp { width:110px; height:110px; transform:rotate(-12deg); opacity:.95; color:#000; font-family:"Arial Black",Arial,sans-serif; }' +
'    .payment-stamp svg { width:100%; height:100%; display:block; }' +
'    .payment-stamp .stamp-main { font-size:34px; font-weight:900; letter-spacing:2px; fill:currentColor; }' +
'    .payment-stamp .stamp-sub  { font-size:11px; font-weight:700; letter-spacing:1px; fill:currentColor; }' +
'    .payment-stamp .stamp-date { font-size:10px; font-weight:600; fill:currentColor; }' +
'    .payment-stamp-wrap.is-watermark { display:block; position:absolute; top:50%; left:50%; transform:translate(-50%,-50%) rotate(-20deg); z-index:0; opacity:.20; margin:0; width:150px; height:150px; }' +
'    .payment-stamp-wrap.is-watermark .payment-stamp { width:100%; height:100%; transform:none; opacity:1; }' +
'    .etr-receipt > *:not(.payment-stamp-wrap.is-watermark) { position:relative; z-index:1; }' +
'    .etr-signature-section { display:flex; justify-content:space-between; gap:14px; margin-top:14px; padding-top:4px; font-size:10px; }' +
'    .etr-signature-section .sig-block { flex:1; text-align:center; }' +
'    .etr-signature-section .sig-line { border-top:1px solid #000; height:14px; margin-bottom:2px; }' +
'    .etr-sale-barcode { text-align:center; margin-top:10px; padding-top:8px; border-top:1px dashed #000; }' +
'    .etr-sale-barcode svg { display:block; margin:0 auto; max-width:100%; height:auto; }' +
'    .etr-footer { text-align:center; border-top:2px dashed #000; padding-top:8px; margin-top:8px; font-size:11px; }' +
'    .etr-footer .etr-thankyou { font-size:12px; font-weight:600; }' +
'    .etr-footer .etr-barcode { display:inline-block; margin-top:6px; padding:1px 6px; font-size:14px; letter-spacing:2px; border-top:1px solid #000; border-bottom:1px solid #000; }' +
'    @media print {' +
'        html, body { width:' + (S.receipt_width || 80) + 'mm !important; margin:0 !important; padding:0 !important; }' +
'        .receipt-wrapper { padding:0; }' +
'        .receipt-container { padding:2mm; }' +
'        .payment-stamp .stamp-main, .payment-stamp .stamp-sub, .payment-stamp .stamp-date { fill:#000 !important; }' +
'        .payment-stamp-wrap.is-watermark { opacity:.35 !important; z-index:-1 !important; }' +
'        .etr-receipt-info { z-index:2; }' +
'    }' +
'</style>' +
'</head>' +
'<body>' +
'<div class="receipt-wrapper"><div class="receipt-container"><div class="etr-receipt">' +

    show('show_receipt_header',
        '<div class="etr-header"><span class="etr-receipt-header-text">' + _esc(S.receipt_header || '') + '</span></div>') +

'    <div class="etr-header">' +
        show('show_logo', logoHtml) +
        show('show_company_name', '<span class="etr-company">' + _esc(S.receipt_company_name || S.company_name || '') + '</span>') +
        show('show_branch', '<span class="etr-details etr-location">' + _esc(S.receipt_address || S.company_address || '') + ' | Branch: ' + _esc(branchName) + '</span>') +
        show('show_company_phone', '<span class="etr-details">Tel: ' + _esc(S.receipt_phone || S.company_phone || '-') + '</span>') +
        show('show_company_email', '<span class="etr-details">Email: ' + _esc(S.receipt_email || S.company_email || '-') + '</span>') +
        show('show_company_pin',   '<span class="etr-details">PIN: ' + _esc(S.company_pin || 'N/A') + '</span>') +
        show('show_receipt_title', '<span class="etr-title">' + _esc(S.receipt_title || 'RECEIPT') + '</span>') +
'    </div>' +

    show('show_receipt_info',
        '<div class="etr-receipt-info">' +
            watermarkStampHtml +
            '<div class="etr-info-cell etr-align-left"><span class="etr-info-label">RCPT No.</span><span class="etr-info-value">#' + _esc(offlineMeta.local_receipt_number) + '</span></div>' +
            '<div class="etr-info-cell etr-align-right"><span class="etr-info-label">Sale Date</span><span class="etr-info-value">' + dateStr + '</span></div>' +
            '<div class="etr-info-cell etr-align-left"><span class="etr-info-label">Served by</span><span class="etr-info-value">' + _esc(saleData.cashier_name || '—') + '</span></div>' +
            '<div class="etr-info-cell etr-align-right"><span class="etr-info-label">Sale Time</span><span class="etr-info-value">' + timeStr + '</span></div>' +
        '</div>') +

    show('show_customer_details',
        '<div class="etr-customer-section">' +
            '<div class="etr-customer-title">Customer Details</div>' +
            '<div class="etr-customer-row"><span class="clabel">Full Name:</span><span class="cvalue">' + _esc(saleData.customer_name || '-') + '</span></div>' +
            show('show_customer_phone', '<div class="etr-customer-row"><span class="clabel">Phone:</span><span class="cvalue">' + _esc(saleData.customer_phone || '-') + '</span></div>') +
        '</div>') +

    show('show_items',
        '<div class="etr-items">' +
            '<div class="item-header">' +
                '<span class="col-no">#</span>' +
                '<span class="col-description">Description</span>' +
                '<span class="col-qty">Qty</span>' +
                '<span class="col-unit">Unit Price</span>' +
                '<span class="col-total">Total</span>' +
                '<span class="col-gap"></span>' +
            '</div>' +
            (itemsHtml || '<div class="etr-item-empty">No items</div>') +
        '</div>') +

    ((S.show_subtotal || S.show_vat || S.show_totals)
        ? '<div class="etr-totals">' +
            show('show_subtotal', '<div class="etr-total-row"><span class="label">Subtotal</span><span class="value">KSh ' + _fmt(subtotal) + '</span></div>') +
            show('show_vat', rate > 0 ? '<div class="etr-total-row vat-included"><span class="label">VAT (incl.)</span><span class="value">KSh ' + _fmt(taxTotal) + '</span></div>' : '') +
            show('show_totals', '<div class="etr-total-row grand-total"><span class="label">TOTAL</span><span class="value">KSh ' + _fmt(grandTotal) + '</span></div>') +
        '</div>'
        : '') +

    show('show_payment_method',
        '<div class="etr-totals" style="border-top:none;padding-top:0;margin-top:4px;">' +
            '<div class="etr-total-row"><span class="label">Payment Method</span><span class="value">' + _esc(paymentLabel || '-') + '</span></div>' +
            (saleData.payment_reference ? '<div class="etr-total-row"><span class="label">Reference</span><span class="value">' + _esc(saleData.payment_reference) + '</span></div>' : '') +
        '</div>') +

    inlineStampHtml +

    show('show_signature',
        '<div class="etr-signature-section">' +
            '<div class="sig-block"><div class="sig-line"></div><div>Customer</div></div>' +
            '<div class="sig-block"><div class="sig-line"></div><div>Cashier</div></div>' +
        '</div>') +

    show('show_sale_barcode',
        '<div class="etr-sale-barcode"><svg id="saleBarcodeSvg" data-code="' + _esc(offlineMeta.local_receipt_number) + '"></svg></div>') +

'    <div class="etr-footer">' +
        show('show_receipt_footer', '<div class="etr-footer-note">' + _esc(S.receipt_footer || '') + '</div>') +
        show('show_thank_you', '<div class="etr-thankyou">' + _esc(S.thank_you_message || 'Thank you for your business!') + '</div>') +
        show('include_barcode', '<div class="etr-barcode">*' + _esc(offlineMeta.local_receipt_number) + '*</div>') +
'    </div>' +

'    <div style="text-align:center;font-size:10px;margin-top:8px;font-weight:bold;">' +
'        This is not official receipt' +
'    </div>' +

'</div></div></div>' +
'<script src="https://cdn.jsdelivr.net/npm/jsbarcode@3.11.6/dist/JsBarcode.all.min.js"><\/script>' +
'<script>' +
'document.addEventListener("DOMContentLoaded", function () {' +
'    var svg = document.getElementById("saleBarcodeSvg");' +
'    if (svg && svg.dataset.code && window.JsBarcode) {' +
'        try {' +
'            JsBarcode(svg, svg.dataset.code, { format:"CODE128", width:1.6, height:50, displayValue:false, margin:0, background:"#ffffff", lineColor:"#000000" });' +
'        } catch (e) { console.warn("Barcode render failed:", e); }' +
'    }' +
'});' +
'<\/script>' +
'</body></html>';
    }

    function showOfflineReceipt(html) {
        var iframe = document.getElementById('offlineReceiptIframe');
        var modal  = document.getElementById('offlineReceiptModal');
        if (!iframe || !modal) {
            console.warn('[offline_receipt] modal elements missing on this page.');
            return;
        }
        iframe.srcdoc = html;
        window._lastOfflineReceiptHTML = html;
        modal.style.display = 'flex';
    }

    function closeOfflineReceiptModal() {
        var modal = document.getElementById('offlineReceiptModal');
        if (modal) modal.style.display = 'none';
    }

    function printOfflineReceipt() {
        var iframe = document.getElementById('offlineReceiptIframe');
        if (!iframe) return;
        try {
            iframe.contentWindow.focus();
            iframe.contentWindow.print();
        } catch (e) {
            console.warn('[offline_receipt] print failed:', e);
            alert('Could not open the print dialog. Use Ctrl+P instead.');
        }
    }

    window.buildOfflineReceiptHTML = buildOfflineReceiptHTML;
    window.showOfflineReceipt      = showOfflineReceipt;
    window.closeOfflineReceiptModal = closeOfflineReceiptModal;
    window.printOfflineReceipt     = printOfflineReceipt;

})();