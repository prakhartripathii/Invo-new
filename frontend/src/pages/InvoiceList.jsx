/**
 * View Invoices — finalized invoices only (Approved + Posted).
 *
 * Layout:
 *   - Main table: equal-width columns, fixed layout. Click any cell (except
 *     action buttons / chevron) to navigate to the invoice detail.
 *   - Chevron expands an inline panel with the invoice's *assets* (per-unit
 *     line items) as a read-only horizontal table. Each asset row has a
 *     "Download" CSV button. There's also a "Download all assets" button.
 */
import { Fragment, useEffect, useMemo, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import { Link, useSearchParams } from 'react-router-dom';
import { format } from 'date-fns';

import toast from 'react-hot-toast';

import StatusBadge from '../components/common/StatusBadge.jsx';
import { SkeletonTable } from '../components/common/Skeleton.jsx';
import {
  fetchInvoices,
  resetFilters,
  setFilter,
} from '../store/slices/invoicesSlice.js';
import { VIEW_STATUSES, STATUS_LABELS } from '../constants/status.js';
import { invoiceApi } from '../services/api.js';
import { saveBlob } from '../utils/download.js';
import { formatMoney } from '../utils/money.js';

const DOWNLOADABLE = new Set(['APPROVED', 'AUTO_APPROVED', 'POSTED']);

function safeStem(inv) {
  const raw = inv.invoice_number || inv.id;
  return String(raw).replace(/[^A-Za-z0-9._-]+/g, '_');
}

// Asset downloads use real backend Excel / PDF endpoints (formatted as
// interactive tables) — no more client-side CSV.

export default function InvoiceList() {
  const dispatch = useDispatch();
  const [params] = useSearchParams();
  const { list, filters, listStatus } = useSelector((s) => s.invoices);
  const preferredCurrency = useSelector((s) => s.ui.currency);
  const [downloadingId, setDownloadingId] = useState(null);
  const [expandedId, setExpandedId] = useState(null);
  // Per-invoice asset bundle: { [invoiceId]: { loading, data, error } }
  const [assetCache, setAssetCache] = useState({});

  const handleDownload = async (inv, fmt, e) => {
    e.stopPropagation();
    if (downloadingId) return;
    const key = `${inv.id}:${fmt}`;
    setDownloadingId(key);
    try {
      const blob =
        fmt === 'pdf'
          ? await invoiceApi.downloadPdf(inv.id)
          : await invoiceApi.downloadXlsx(inv.id);
      const ext = fmt === 'pdf' ? 'pdf' : 'xlsx';
      saveBlob(blob, `invoice_${safeStem(inv)}.${ext}`);
    } catch (err) {
      toast.error(err?.response?.data?.detail || err?.message || 'Download failed');
    } finally {
      setDownloadingId(null);
    }
  };

  const toggleExpand = (inv, e) => {
    e.stopPropagation();
    const next = expandedId === inv.id ? null : inv.id;
    setExpandedId(next);
    if (next && !assetCache[inv.id]) {
      setAssetCache((c) => ({ ...c, [inv.id]: { loading: true } }));
      invoiceApi
        .productDetails(inv.id)
        .then((res) =>
          setAssetCache((c) => ({
            ...c,
            [inv.id]: { loading: false, data: res },
          })),
        )
        .catch((err) =>
          setAssetCache((c) => ({
            ...c,
            [inv.id]: {
              loading: false,
              error: err?.response?.data?.detail || 'Failed to load assets',
            },
          })),
        );
    }
  };

  // On mount: pick up ?status= from URL (only if it's an allowed view status).
  useEffect(() => {
    const statusParam = params.get('status');
    if (statusParam && VIEW_STATUSES.includes(statusParam)) {
      dispatch(setFilter({ status: statusParam, page: 1 }));
    } else {
      dispatch(setFilter({ status: '', page: 1 }));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    dispatch(fetchInvoices());
  }, [dispatch, filters]);

  const visibleItems = useMemo(() => {
    if (filters.status) return list.items;
    return list.items.filter((i) => VIEW_STATUSES.includes(i.status));
  }, [list.items, filters.status]);

  const onFilter = (patch) => dispatch(setFilter(patch));

  return (
    <>
      <div className="page-header">
        <div>
          <h1>View Invoices</h1>
          <div className="page-header__subtitle">
            Approved & Posted invoices · {visibleItems.length} on this page
          </div>
        </div>
        <button className="btn btn--ghost" onClick={() => dispatch(resetFilters())}>
          Clear filters
        </button>
      </div>

      <div className="filter-bar">
        <input
          className="input"
          placeholder="Search vendor, invoice #, filename…"
          value={filters.search}
          onChange={(e) => onFilter({ search: e.target.value })}
        />
        <select
          className="select"
          value={filters.status}
          onChange={(e) => onFilter({ status: e.target.value })}
        >
          <option value="">All (Approved + Posted)</option>
          {VIEW_STATUSES.map((s) => (
            <option key={s} value={s}>
              {STATUS_LABELS[s]}
            </option>
          ))}
        </select>
        <input
          className="input"
          type="date"
          value={filters.date_from}
          onChange={(e) => onFilter({ date_from: e.target.value })}
        />
        <input
          className="input"
          type="date"
          value={filters.date_to}
          onChange={(e) => onFilter({ date_to: e.target.value })}
        />
        <select
          className="select"
          value={`${filters.sort_by}:${filters.sort_dir}`}
          onChange={(e) => {
            const [sort_by, sort_dir] = e.target.value.split(':');
            onFilter({ sort_by, sort_dir });
          }}
        >
          <option value="created_at:desc">Newest first</option>
          <option value="created_at:asc">Oldest first</option>
          <option value="total_amount:desc">Amount (high → low)</option>
          <option value="total_amount:asc">Amount (low → high)</option>
          <option value="vendor_name:asc">Vendor (A → Z)</option>
        </select>
      </div>

      {listStatus === 'loading' && visibleItems.length === 0 ? (
        <SkeletonTable />
      ) : visibleItems.length === 0 ? (
        <div className="empty-state">No approved or posted invoices yet.</div>
      ) : (
        <div className="card" style={{ padding: 0, overflow: 'hidden' }}>
          {/*
            Wide column set per spec — wrapped in a horizontal scroller.
            The data columns share an equal fixed width (160px each) so
            spacing stays uniform regardless of cell content. Chevron, SNO
            and Download are narrower fixed columns.
          */}
          <div style={{ overflowX: 'auto' }}>
            <table
              className="table table--interactive"
              style={{ tableLayout: 'fixed', minWidth: 2700 }}
            >
              <colgroup>
                <col style={{ width: 36 }} />
                <col style={{ width: 60 }} />
                {/* 13 equal flex columns at 160px each. */}
                {Array.from({ length: 13 }).map((_, i) => (
                  <col key={`d${i}`} style={{ width: 160 }} />
                ))}
                <col style={{ width: 110 }} /> {/* Status */}
                <col style={{ width: 130 }} /> {/* Uploaded */}
                <col style={{ width: 140 }} /> {/* Download */}
              </colgroup>
              <thead>
                <tr>
                  <th></th>
                  <th>SNO.</th>
                  <th>Vendor Name</th>
                  <th>GST Number</th>
                  <th>Invoice Number</th>
                  <th>Invoice Date</th>
                  <th>Total Basic Amount</th>
                  <th>CGST Amount</th>
                  <th>SGST Amount</th>
                  <th>IGST Amount</th>
                  <th>Total Invoice Amount</th>
                  <th>Total Units / Qty</th>
                  <th>Delivery Location</th>
                  <th>Delivery Details</th>
                  <th>Terms &amp; Conditions</th>
                  <th>Status</th>
                  <th>Uploaded</th>
                  <th>Download</th>
                </tr>
              </thead>
              <tbody>
                {visibleItems.map((inv, idx) => {
                  const sno = inv.sno ?? (list.page - 1) * (list.size || 20) + idx + 1;
                  const isOpen = expandedId === inv.id;
                  const bundle = assetCache[inv.id];
                  // Always format money in the user's chosen display
                  // currency. INR is the default; switching the Topbar
                  // currency converts everything. `inv.currency` stays
                  // INR for INR invoices (after our backend fix).
                  const fmt = (n) =>
                    n != null
                      ? formatMoney(
                          n,
                          inv.currency || 'INR',
                          preferredCurrency,
                        )
                      : null;
                  const muted = <span className="muted">—</span>;
                  return (
                    <Fragment key={inv.id}>
                      <tr
                        onClick={() => (window.location.href = `/invoices/${inv.id}`)}
                      >
                        <td onClick={(e) => toggleExpand(inv, e)}>
                          <button
                            type="button"
                            className="row-toggle"
                            aria-expanded={isOpen}
                            aria-label={isOpen ? 'Collapse details' : 'Expand details'}
                            onClick={(e) => toggleExpand(inv, e)}
                          >
                            {isOpen ? '▾' : '▸'}
                          </button>
                        </td>
                        <td className="mono">{sno}</td>
                        <td className="cell-truncate" title={inv.vendor_name || ''}>
                          {inv.vendor_name || muted}
                          <div
                            className="muted mono"
                            style={{
                              fontSize: 11,
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap',
                            }}
                            title={inv.original_filename}
                          >
                            {inv.original_filename}
                          </div>
                        </td>
                        <td className="mono cell-truncate" title={inv.gst_number || ''}>
                          {inv.gst_number || muted}
                        </td>
                        <td className="cell-truncate" title={inv.invoice_number || ''}>
                          <Link to={`/invoices/${inv.id}`}>
                            {inv.invoice_number || muted}
                          </Link>
                        </td>
                        <td>
                          {inv.invoice_date
                            ? format(new Date(inv.invoice_date), 'MMM d, yyyy')
                            : muted}
                        </td>
                        <td className="mono">{fmt(inv.subtotal) || muted}</td>
                        <td className="mono">{fmt(inv.cgst) || muted}</td>
                        <td className="mono">{fmt(inv.gst) || muted}</td>
                        <td className="mono">{fmt(inv.igst) || muted}</td>
                        <td className="mono">{fmt(inv.total_amount) || muted}</td>
                        <td className="mono">
                          {inv.total_quantity != null
                            ? Number(inv.total_quantity).toLocaleString()
                            : muted}
                        </td>
                        <td className="cell-truncate" title={inv.delivery_location || ''}>
                          {inv.delivery_location || muted}
                        </td>
                        <td className="cell-truncate" title={inv.delivery_details || ''}>
                          {inv.delivery_details || muted}
                        </td>
                        <td className="cell-truncate" title={inv.terms_and_conditions || ''}>
                          {inv.terms_and_conditions || muted}
                        </td>
                        <td>
                          <StatusBadge status={inv.status} />
                        </td>
                        <td className="muted">
                          {format(new Date(inv.created_at), 'MMM d, HH:mm')}
                        </td>
                        <td onClick={(e) => e.stopPropagation()}>
                          {DOWNLOADABLE.has(inv.status) ? (
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                type="button"
                                className="btn btn--ghost btn--sm"
                                disabled={downloadingId === `${inv.id}:pdf`}
                                onClick={(e) => handleDownload(inv, 'pdf', e)}
                                title="Download as PDF"
                              >
                                {downloadingId === `${inv.id}:pdf` ? '…' : 'PDF'}
                              </button>
                              <button
                                type="button"
                                className="btn btn--ghost btn--sm"
                                disabled={downloadingId === `${inv.id}:xlsx`}
                                onClick={(e) => handleDownload(inv, 'xlsx', e)}
                                title="Download as Excel"
                              >
                                {downloadingId === `${inv.id}:xlsx` ? '…' : 'Excel'}
                              </button>
                            </div>
                          ) : (
                            muted
                          )}
                        </td>
                      </tr>

                      {isOpen && (
                        <tr className="row-expanded">
                          <td
                            colSpan={18}
                            onClick={(e) => e.stopPropagation()}
                            style={{ padding: 0 }}
                          >
                            <AssetPanel
                              invoice={inv}
                              bundle={bundle}
                              preferredCurrency={preferredCurrency}
                            />
                          </td>
                        </tr>
                      )}
                    </Fragment>
                );
              })}
            </tbody>
          </table>
          </div>
        </div>
      )}

      <div className="pagination">
        <span className="pagination__info">
          Page {list.page} / {list.pages}
        </span>
        <button
          onClick={() => onFilter({ page: Math.max(1, list.page - 1) })}
          disabled={list.page <= 1}
        >
          Previous
        </button>
        <button
          onClick={() => onFilter({ page: Math.min(list.pages, list.page + 1) })}
          disabled={list.page >= list.pages}
        >
          Next
        </button>
      </div>
    </>
  );
}

/* ===================================================================
 * AssetPanel — read-only horizontal table of assets + CSV downloads.
 * =================================================================== */
function AssetPanel({ invoice, bundle, preferredCurrency }) {
  // All hooks must run unconditionally before any early returns —
  // declaring `busyAll` after the loading/error guards below would
  // violate Rules of Hooks and crash with "Rendered more hooks than
  // during the previous render".
  const [downloadingAssetId, setDownloadingAssetId] = useState(null);
  const [busyAll, setBusyAll] = useState(null); // 'xlsx' | 'pdf' | null

  if (!bundle || bundle.loading) {
    return <div style={{ padding: 16 }} className="muted">Loading assets…</div>;
  }
  if (bundle.error) {
    return <div style={{ padding: 16 }} className="muted">{bundle.error}</div>;
  }
  const data = bundle.data;
  const assets = data?.assets || [];
  const items = data?.items || [];
  const itemById = new Map(items.map((i) => [i.id, i]));

  const triggerBlob = async (blobP, filename) => {
    try {
      const blob = await blobP;
      saveBlob(blob, filename);
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Download failed');
    }
  };

  const downloadAll = async (kind) => {
    if (busyAll) return;
    setBusyAll(kind);
    const stem = safeStem(invoice);
    try {
      if (kind === 'xlsx') {
        await triggerBlob(invoiceApi.downloadAssetsXlsx(invoice.id), `assets_${stem}.xlsx`);
      } else {
        await triggerBlob(invoiceApi.downloadAssetsPdf(invoice.id), `assets_${stem}.pdf`);
      }
    } finally {
      setBusyAll(null);
    }
  };

  const downloadOne = async (asset, kind) => {
    if (downloadingAssetId) return;
    setDownloadingAssetId(`${asset.id}:${kind}`);
    const stem = `${safeStem(invoice)}_asset_${asset.asset_index}`;
    try {
      if (kind === 'xlsx') {
        await triggerBlob(
          invoiceApi.downloadAssetXlsx(invoice.id, asset.id),
          `${stem}.xlsx`,
        );
      } else {
        await triggerBlob(
          invoiceApi.downloadAssetPdf(invoice.id, asset.id),
          `${stem}.pdf`,
        );
      }
    } finally {
      setDownloadingAssetId(null);
    }
  };

  const fmtAmt = (n) =>
    n == null
      ? '—'
      : formatMoney(n, invoice.currency || 'INR', preferredCurrency);

  return (
    <div className="asset-panel">
      <div className="asset-panel__head">
        <div>
          <strong>Assets</strong>{' '}
          <span className="muted" style={{ fontSize: 12 }}>
            ({assets.length} {assets.length === 1 ? 'unit' : 'units'} from{' '}
            {items.length} line {items.length === 1 ? 'item' : 'items'})
          </span>
        </div>
        <div className="row" style={{ gap: 8 }}>
          <Link
            to={`/invoices/${invoice.id}/product-details`}
            className="btn btn--ghost btn--sm"
          >
            Edit assets →
          </Link>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => downloadAll('pdf')}
            disabled={!assets.length || busyAll}
            title="Download all assets as PDF"
          >
            {busyAll === 'pdf' ? '…' : 'PDF'}
          </button>
          <button
            type="button"
            className="btn btn--primary btn--sm"
            onClick={() => downloadAll('xlsx')}
            disabled={!assets.length || busyAll}
            title="Download all assets as interactive Excel"
          >
            {busyAll === 'xlsx' ? '…' : 'Excel'}
          </button>
        </div>
      </div>

      {assets.length === 0 ? (
        <div className="muted" style={{ padding: 16 }}>
          No assets — the invoice's line items couldn't be expanded
          (typically a scanned/image upload).
        </div>
      ) : (
        <div style={{ overflowX: 'auto' }}>
          <table className="asset-table">
            <thead>
              <tr>
                <th style={{ width: 50 }}>#</th>
                <th>Asset Name</th>
                <th>Brand</th>
                <th>Model No.</th>
                <th>Serial No.</th>
                <th>Description</th>
                <th>Base</th>
                <th>GST</th>
                <th>Total</th>
                <th>Warranty Start</th>
                <th>Warranty End</th>
                <th>Source Item</th>
                <th style={{ width: 150 }}>Download</th>
              </tr>
            </thead>
            <tbody>
              {assets.map((a) => {
                const sourceItem = itemById.get(a.invoice_item_id);
                return (
                  <tr key={a.id}>
                    <td className="mono">{a.asset_index}</td>
                    <td title={a.asset_name || ''}>
                      {a.asset_name || <span className="muted">—</span>}
                    </td>
                    <td>{a.brand || <span className="muted">—</span>}</td>
                    <td>{a.model_number || <span className="muted">—</span>}</td>
                    <td>{a.serial_number || <span className="muted">—</span>}</td>
                    <td title={a.description || ''} className="cell-truncate">
                      {a.description || <span className="muted">—</span>}
                    </td>
                    <td className="mono">{fmtAmt(a.base_amount)}</td>
                    <td className="mono">{fmtAmt(a.gst_amount)}</td>
                    <td className="mono">{fmtAmt(a.total_amount)}</td>
                    <td>{a.warranty_start_date || <span className="muted">—</span>}</td>
                    <td>{a.warranty_end_date || <span className="muted">—</span>}</td>
                    <td className="muted" title={sourceItem?.description || ''}>
                      {sourceItem
                        ? `Line ${sourceItem.line_number}`
                        : <span className="muted">—</span>}
                    </td>
                    <td>
                      <div className="row" style={{ gap: 4 }}>
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          disabled={downloadingAssetId === `${a.id}:pdf`}
                          onClick={() => downloadOne(a, 'pdf')}
                          title="Download this asset as PDF"
                        >
                          {downloadingAssetId === `${a.id}:pdf` ? '…' : 'PDF'}
                        </button>
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          disabled={downloadingAssetId === `${a.id}:xlsx`}
                          onClick={() => downloadOne(a, 'xlsx')}
                          title="Download this asset as Excel"
                        >
                          {downloadingAssetId === `${a.id}:xlsx` ? '…' : 'Excel'}
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
