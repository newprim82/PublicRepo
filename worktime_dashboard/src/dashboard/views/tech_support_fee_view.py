import hashlib
import re
from typing import Any, Dict, List

import pandas as pd
import streamlit as st

from ...database.supabase_client import db_manager
from ...services.cost_vault_service import CostVaultService
from ...services.tech_support_fee_service import (
    KOREAN_WEEKDAYS,
    TECH_SUPPORT_FEE_DDL,
    build_display_dataframe,
    build_export_filename,
    export_tech_support_excel,
    parse_site_sheet_excel,
)
from .cost_estimation_view import render_cost_vault_gateway


@st.cache_data(show_spinner=False)
def _cached_parse_site_excel(file_hash: str, file_bytes: bytes, filename: str) -> Dict[str, Any]:
    return parse_site_sheet_excel(file_bytes, filename=filename)


def _apply_billing_ym_to_records(records: List[Dict[str, Any]], billing_ym: str) -> List[Dict[str, Any]]:
    updated: List[Dict[str, Any]] = []
    for r in records:
        item = dict(r)
        item["billing_ym"] = billing_ym
        updated.append(item)
    return updated


def _build_column_config(columns: List[str]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "귀속연월": st.column_config.TextColumn("귀속연월", width="small"),
        "사이트명": st.column_config.TextColumn("사이트명", width="medium"),
        "사업본부 구분": st.column_config.TextColumn("사업본부 구분", width="small"),
        "영업 담당자": st.column_config.TextColumn("영업 담당자", width="small"),
        "작성 부서명": st.column_config.TextColumn("작성 부서명", width="small"),
        "작성자명": st.column_config.TextColumn("작성자명", width="small"),
        "직급": st.column_config.TextColumn("직급", width="small"),
        "등급": st.column_config.TextColumn("등급", width="small"),
        "단가": st.column_config.NumberColumn("단가", format="%d원", width="small"),
        "지원유형": st.column_config.TextColumn("지원유형", width="medium"),
        "작업명": st.column_config.TextColumn("작업명", width="large"),
        "작업일": st.column_config.TextColumn("작업일", width="small"),
        "요일": st.column_config.TextColumn("요일", width="small"),
        "지원공수": st.column_config.NumberColumn("지원공수", format="%.2f", width="small"),
        "작업 건": st.column_config.NumberColumn("작업 건", format="%d", width="small"),
        "합계": st.column_config.NumberColumn("합계", format="%d원", width="medium"),
        "[금액조정] 지원공수": st.column_config.NumberColumn("[금액조정] 지원공수", format="%.2f", width="small"),
        "[금액조정] 작업 건": st.column_config.NumberColumn("[금액조정] 작업 건", format="%d", width="small"),
        "[금액조정] 합계2": st.column_config.NumberColumn("[금액조정] 합계2", format="%d원", width="medium"),
        "[금액조정] 비고": st.column_config.TextColumn("[금액조정] 비고", width="medium"),
    }
    return {c: cfg[c] for c in columns if c in cfg}


def render_tech_support_fee_view():
    """🧾 비용산정 > 기술지원료 (월별 엑셀 '사이트' 탭 DB 적재 & 누적 조회)"""
    st.markdown("""
    <style>
    .tsf-title {
        font-size: 21px !important;
        font-weight: 800 !important;
        color: #002d42 !important;
        letter-spacing: -0.4px;
        display: flex;
        align-items: center;
        gap: 8px;
    }
    .tsf-desc {
        font-size: 13px !important;
        color: #475569 !important;
        margin-top: 4px;
        font-weight: 500;
    }
    .tsf-kpi-row {
        display: flex;
        gap: 14px;
        margin: 10px 0 18px 0;
        flex-wrap: wrap;
    }
    .tsf-kpi-card {
        flex: 1;
        min-width: 180px;
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 10px;
        padding: 14px 16px;
        box-shadow: 0 2px 8px rgba(0, 45, 66, 0.05);
    }
    .tsf-kpi-card.navy { border-top: 5px solid #005073; }
    .tsf-kpi-card.teal { border-top: 5px solid #0d9488; }
    .tsf-kpi-card.blue { border-top: 5px solid #0284c7; }
    .tsf-kpi-card.amber { border-top: 5px solid #d97706; }
    .tsf-kpi-label {
        font-size: 12px;
        font-weight: 700;
        color: #64748b;
        margin-bottom: 4px;
    }
    .tsf-kpi-val {
        font-size: 24px;
        font-weight: 900;
        color: #0f172a;
        letter-spacing: -0.4px;
    }
    .tsf-kpi-sub {
        margin-top: 4px;
        font-size: 11.5px;
        font-weight: 600;
        color: #475569;
    }
    </style>
    """, unsafe_allow_html=True)

    # 비용 보안 금고 잠금 검사
    if not CostVaultService.is_unlocked():
        render_cost_vault_gateway()
        return

    try:
        col_title, col_lock = st.columns([7.5, 2.5], vertical_alignment="center")
    except TypeError:
        col_title, col_lock = st.columns([7.5, 2.5])

    with col_title:
        st.markdown("""
        <div style="margin-bottom: 8px;">
            <div class="tsf-title"><span>🧾</span><span>기술지원료 (사이트별 월간 정산 DB)</span></div>
            <div class="tsf-desc">매월 기술지원료 엑셀의 3번째 탭(<b>사이트</b>) 내역을 Supabase DB에 월별로 누적 저장하고 요일 포함 상세 내역을 통합 조회합니다.</div>
        </div>
        """, unsafe_allow_html=True)

    with col_lock:
        if st.button("🔓 금고 열림 (클릭 시 잠금)", key="btn_tsf_vault_lock", use_container_width=True):
            CostVaultService.lock()
            st.cache_data.clear()
            st.toast("🔒 비용 금고가 잠겼습니다.", icon="ℹ️")
            st.rerun()

    # Supabase 테이블 생성 여부 점검 및 SQL 안내
    sb_ready, sb_msg = db_manager.check_tech_support_table_ready()
    if db_manager.use_supabase and not sb_ready:
        st.warning("⚠️ Supabase 클라우드에 `worktime_tech_support_fees` 테이블이 아직 생성되지 않았습니다. 아래 SQL을 Supabase **SQL Editor**에서 1회 실행한 뒤 새로고침해 주세요. (실행 전에는 로컬 DB에만 저장됩니다.)")
        with st.expander("🛠️ Supabase 테이블 생성 SQL 스크립트 열기 (복사 후 SQL Editor 실행)", expanded=True):
            st.code(TECH_SUPPORT_FEE_DDL, language="sql")
            if st.button("🔄 Supabase 테이블 연결 다시 확인", key="btn_tsf_recheck_sb"):
                st.rerun()

    # 기존 저장 데이터 조회
    df_db = db_manager.fetch_tech_support_fees()
    existing_months = (
        sorted(df_db["billing_ym"].dropna().astype(str).unique(), reverse=True)
        if not df_db.empty and "billing_ym" in df_db.columns
        else []
    )

    tab_query, tab_upload = st.tabs(["📊 누적 DB 조회 & 내역", "📥 월별 엑셀 업로드 & 저장"])

    # ----------------------------------------------------------
    # 탭 1: 누적 DB 조회 · 필터링 · 엑셀 다운로드
    # ----------------------------------------------------------
    with tab_query:
        if df_db.empty:
            st.info("💡 아직 DB에 적재된 기술지원료 내역이 없습니다. 오른쪽 **[📥 월별 엑셀 업로드 & 저장]** 탭에서 월별 엑셀 파일을 업로드해 주세요.")
        else:
            total_rows = len(df_db)
            total_sites = df_db["site_name"].nunique() if "site_name" in df_db.columns else 0
            sum_adj_h = float(pd.to_numeric(df_db["adj_support_hours"], errors="coerce").fillna(0).sum())
            sum_orig_amt = int(pd.to_numeric(df_db["total_amount"], errors="coerce").fillna(0).sum())
            sum_adj_amt = int(pd.to_numeric(df_db["adj_total_amount"], errors="coerce").fillna(0).sum())

            # 월별 적재 요약 현황
            with st.expander(f"📅 월별 DB 적재 현황 ({len(existing_months)}개월 / 총 {total_rows:,}건)", expanded=False):
                ym_summary = (
                    df_db.groupby("billing_ym", as_index=False)
                    .agg(
                        건수=("row_seq", "count"),
                        사이트수=("site_name", "nunique"),
                        조정지원공수=("adj_support_hours", "sum"),
                        원본합계=("total_amount", "sum"),
                        금액조정합계2=("adj_total_amount", "sum"),
                    )
                    .sort_values("billing_ym", ascending=False)
                )
                st.dataframe(
                    ym_summary,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "billing_ym": st.column_config.TextColumn("귀속연월"),
                        "건수": st.column_config.NumberColumn("건수", format="%d건"),
                        "사이트수": st.column_config.NumberColumn("사이트 수", format="%d개사"),
                        "조정지원공수": st.column_config.NumberColumn("[조정] 지원공수", format="%.2fh"),
                        "원본합계": st.column_config.NumberColumn("원본 합계", format="%d원"),
                        "금액조정합계2": st.column_config.NumberColumn("[금액조정] 합계2", format="%d원"),
                    },
                )
                del_col1, del_col2 = st.columns([3, 1])
                with del_col1:
                    del_ym = st.selectbox("삭제할 귀속연월 선택", options=existing_months, key="tsf_delete_ym_sel")
                with del_col2:
                    st.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
                    if st.button("🗑️ 선택 월 삭제", key="btn_tsf_delete_ym", use_container_width=True):
                        if db_manager.delete_tech_support_fees_by_month(del_ym):
                            st.toast(f"🗑️ {del_ym} 기술지원료 데이터를 삭제했습니다.", icon="✅")
                            st.rerun()
                        else:
                            st.error("월별 삭제 중 일부 오류가 발생했습니다.")

            # 필터 영역
            f_col1, f_col2, f_col3, f_col4 = st.columns([2, 2, 2, 2])
            with f_col1:
                sel_yms = st.multiselect(
                    "귀속연월 (누적 다중 선택)",
                    options=existing_months,
                    default=[existing_months[0]] if existing_months else [],
                    key="tsf_filter_yms",
                )
            df_f = df_db[df_db["billing_ym"].isin(sel_yms)].copy() if sel_yms else df_db.copy()

            with f_col2:
                site_opts = sorted(df_f["site_name"].dropna().astype(str).unique())
                sel_sites = st.multiselect("사이트명", options=site_opts, default=[], key="tsf_filter_sites")
            with f_col3:
                dept_opts = sorted(df_f["author_dept"].dropna().astype(str).unique())
                sel_depts = st.multiselect("작성 부서명", options=dept_opts, default=[], key="tsf_filter_depts")
            with f_col4:
                weekday_opts = [w for w in KOREAN_WEEKDAYS if w in set(df_f["work_weekday"].dropna().astype(str))]
                sel_weekdays = st.multiselect("요일", options=weekday_opts, default=[], key="tsf_filter_weekdays")

            f_col5, f_col6, f_col7 = st.columns([2, 2, 4])
            with f_col5:
                author_opts = sorted(df_f["author_name"].dropna().astype(str).unique())
                sel_authors = st.multiselect("작성자명", options=author_opts, default=[], key="tsf_filter_authors")
            with f_col6:
                type_opts = sorted(df_f["support_type"].dropna().astype(str).unique())
                sel_types = st.multiselect("지원유형", options=type_opts, default=[], key="tsf_filter_types")
            with f_col7:
                search_kw = st.text_input("작업명 / 영업담당자 / 비고 검색", value="", key="tsf_filter_search", placeholder="키워드 입력")

            if sel_sites:
                df_f = df_f[df_f["site_name"].isin(sel_sites)]
            if sel_depts:
                df_f = df_f[df_f["author_dept"].isin(sel_depts)]
            if sel_weekdays:
                df_f = df_f[df_f["work_weekday"].isin(sel_weekdays)]
            if sel_authors:
                df_f = df_f[df_f["author_name"].isin(sel_authors)]
            if sel_types:
                df_f = df_f[df_f["support_type"].isin(sel_types)]
            if search_kw.strip():
                kw = search_kw.strip()
                mask = (
                    df_f["task_name"].fillna("").astype(str).str.contains(kw, case=False, na=False)
                    | df_f["sales_rep"].fillna("").astype(str).str.contains(kw, case=False, na=False)
                    | df_f["note"].fillna("").astype(str).str.contains(kw, case=False, na=False)
                    | df_f["site_name"].fillna("").astype(str).str.contains(kw, case=False, na=False)
                )
                df_f = df_f[mask]

            # KPI 4종
            f_cnt = len(df_f)
            f_sites = df_f["site_name"].nunique() if not df_f.empty else 0
            f_adj_h = float(pd.to_numeric(df_f["adj_support_hours"], errors="coerce").fillna(0).sum()) if not df_f.empty else 0.0
            f_orig_amt = int(pd.to_numeric(df_f["total_amount"], errors="coerce").fillna(0).sum()) if not df_f.empty else 0
            f_adj_amt = int(pd.to_numeric(df_f["adj_total_amount"], errors="coerce").fillna(0).sum()) if not df_f.empty else 0
            amt_diff = f_adj_amt - f_orig_amt
            diff_label = f"+{amt_diff:,}원" if amt_diff > 0 else (f"{amt_diff:,}원" if amt_diff < 0 else "조정 차액 0원")

            st.markdown(f"""
            <div class="tsf-kpi-row">
                <div class="tsf-kpi-card navy">
                    <div class="tsf-kpi-label">조회 작업 건수</div>
                    <div class="tsf-kpi-val">{f_cnt:,}건</div>
                    <div class="tsf-kpi-sub">대상 사이트 {f_sites:,}개사 (전체 누적 {total_rows:,}건)</div>
                </div>
                <div class="tsf-kpi-card teal">
                    <div class="tsf-kpi-label">[금액조정] 지원공수</div>
                    <div class="tsf-kpi-val">{f_adj_h:,.2f}h</div>
                    <div class="tsf-kpi-sub">전체 누적 {sum_adj_h:,.2f}h</div>
                </div>
                <div class="tsf-kpi-card blue">
                    <div class="tsf-kpi-label">원본 합계 (조정 전)</div>
                    <div class="tsf-kpi-val">{f_orig_amt:,}원</div>
                    <div class="tsf-kpi-sub">전체 누적 {sum_orig_amt:,}원</div>
                </div>
                <div class="tsf-kpi-card amber">
                    <div class="tsf-kpi-label">[금액조정] 합계2</div>
                    <div class="tsf-kpi-val">{f_adj_amt:,}원</div>
                    <div class="tsf-kpi-sub">조정 차액: {diff_label} (전체 {sum_adj_amt:,}원)</div>
                </div>
            </div>
            """, unsafe_allow_html=True)

            # 상세 테이블 + 엑셀 다운로드
            include_ym = len(sel_yms) != 1
            disp_df = build_display_dataframe(df_f, include_billing_ym=include_ym)

            act_l, act_r = st.columns([6, 2])
            with act_l:
                st.caption(f"표시 컬럼: 사이트명 ~ [금액조정] 비고 (작업일 뒤 요일 포함 · 총 {len(disp_df):,}행)")
            with act_r:
                export_fname, export_tag = build_export_filename(sel_yms, sel_authors)
                excel_bytes = export_tech_support_excel(df_f, title_label=export_tag)
                st.download_button(
                    label="📥 조회 결과 엑셀 다운로드",
                    data=excel_bytes,
                    file_name=export_fname,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )

            st.dataframe(
                disp_df,
                use_container_width=True,
                hide_index=True,
                height=560,
                column_config=_build_column_config(list(disp_df.columns)),
            )

    # ----------------------------------------------------------
    # 탭 2: 월별 엑셀 파일 다중 업로드 · 검산 · Supabase DB 저장
    # ----------------------------------------------------------
    with tab_upload:
        last_report = st.session_state.pop("tsf_last_upload_report", None)
        if last_report:
            if last_report.get("all_supabase_synced"):
                st.success(last_report["summary_msg"])
            elif last_report.get("any_local_saved"):
                st.warning(last_report["summary_msg"])
            else:
                st.error(last_report["summary_msg"])
            if last_report.get("details"):
                st.dataframe(
                    pd.DataFrame(last_report["details"]),
                    use_container_width=True,
                    hide_index=True,
                )

        st.markdown("""
        <div style="background: #f0f9ff; border: 1px solid #bae6fd; border-left: 5px solid #0284c7; border-radius: 8px; padding: 11px 15px; margin-bottom: 12px; font-size: 13px; color: #0f172a; line-height: 1.55;">
            <span style="font-weight: 800; color: #0369a1;">📌 Note.</span>
            엑셀 업로드 후 DB 저장 시 <b>이미 등록된 귀속연월의 정보가 있는 경우, 기존 데이터는 삭제되고 신규 업로드한 파일의 내역으로 자동 덮어씌워집니다.</b>
        </div>
        """, unsafe_allow_html=True)

        uploader_nonce = int(st.session_state.get("tsf_uploader_nonce", 0))
        uploaded_files = st.file_uploader(
            "매월 기술지원료 엑셀 파일(.xlsx)을 업로드하세요 (여러 파일 동시 선택 가능 · 3번째 탭 '사이트' 자동 인식)",
            type=["xlsx"],
            accept_multiple_files=True,
            key=f"tsf_excel_uploader_{uploader_nonce}",
        )

        if uploaded_files:
            parsed_items: List[Dict[str, Any]] = []
            parse_errors: List[tuple[str, str]] = []

            for idx, uf in enumerate(uploaded_files):
                file_bytes = uf.getvalue()
                file_hash = hashlib.md5(file_bytes).hexdigest()
                try:
                    parsed = _cached_parse_site_excel(file_hash, file_bytes, uf.name)
                    parsed_items.append({
                        "idx": idx,
                        "filename": uf.name,
                        "file_hash": file_hash,
                        "parsed": parsed,
                    })
                except Exception as e:
                    parse_errors.append((uf.name, str(e)))

            for fname, err_msg in parse_errors:
                st.error(f"❌ **{fname}** 파싱 실패 (저장 제외): {err_msg}")

            if parsed_items:
                st.markdown(f"##### 📋 업로드 파일별 귀속연월 확인 및 정합성 검산 ({len(parsed_items)}개 파일)")

                invalid_yms: List[str] = []
                ym_counter: Dict[str, List[str]] = {}

                for item in parsed_items:
                    parsed = item["parsed"]
                    recon = parsed["reconciliation"]
                    excel_totals = parsed["excel_totals"]
                    suggested_ym = parsed["suggested_billing_ym"]

                    try:
                        c_name, c_ym, c_stat = st.columns([3.0, 1.5, 5.5], vertical_alignment="center")
                    except TypeError:
                        c_name, c_ym, c_stat = st.columns([3.0, 1.5, 5.5])

                    with c_name:
                        st.markdown(f"**📄 {item['filename']}**  \n:gray[시트: {parsed['sheet_name']} · 요약행 {parsed['skipped_summary_rows']}건 제외]")
                    with c_ym:
                        target_ym = st.text_input(
                            "귀속연월 (YYYY-MM)",
                            value=suggested_ym,
                            key=f"tsf_billing_ym_{item['idx']}_{item['file_hash']}",
                            label_visibility="collapsed" if len(parsed_items) > 1 and item["idx"] > 0 else "visible",
                        ).strip()
                    with c_stat:
                        if excel_totals is not None and recon["is_matched"]:
                            st.success(
                                f"✅ 100% 일치 · **{recon['detail_rows']:,}건** · "
                                f"**{recon['parsed_adj_hours']:,.2f}h** · "
                                f"**{recon['parsed_adj_amount']:,}원**"
                            )
                        elif excel_totals is not None:
                            st.warning(
                                f"⚠️ 합계 차이 · 엑셀({excel_totals['adj_task_count']:,}건/{excel_totals['adj_support_hours']:,.2f}h/{excel_totals['adj_total_amount']:,}원) "
                                f"vs 파싱({recon['parsed_adj_count']:,}건/{recon['parsed_adj_hours']:,.2f}h/{recon['parsed_adj_amount']:,}원)"
                            )
                        else:
                            st.info(
                                f"ℹ️ 파싱 완료 · **{recon['detail_rows']:,}건** · "
                                f"**{recon['parsed_adj_hours']:,.2f}h** · "
                                f"**{recon['parsed_adj_amount']:,}원**"
                            )

                    item["target_ym"] = target_ym
                    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", target_ym):
                        invalid_yms.append(f"{item['filename']} ({target_ym or '공란'})")
                    else:
                        ym_counter.setdefault(target_ym, []).append(item["filename"])

                dup_yms = {ym: names for ym, names in ym_counter.items() if len(names) > 1}
                if invalid_yms:
                    st.error(f"❌ 정산 귀속연월은 `YYYY-MM` 형식(예: `2026-01`)이어야 합니다: {', '.join(invalid_yms)}")
                if dup_yms:
                    dup_desc = ", ".join(f"{ym} ({len(names)}개 파일)" for ym, names in dup_yms.items())
                    st.error(f"❌ 동일한 귀속연월이 중복 지정되었습니다: {dup_desc}. 각 파일의 귀속연월이 겹치지 않게 수정해 주세요.")

                # 기존 DB 교체 대상 안내
                existing_counts = (
                    df_db["billing_ym"].value_counts().to_dict()
                    if not df_db.empty and "billing_ym" in df_db.columns
                    else {}
                )
                replace_targets = [
                    f"{item['target_ym']} ({existing_counts[item['target_ym']]:,}건)"
                    for item in parsed_items
                    if item["target_ym"] in existing_counts and item["target_ym"] not in dup_yms
                ]
                if replace_targets:
                    st.warning(f"⚠️ 이미 DB에 저장된 월은 새 엑셀 내역으로 교체(덮어쓰기)됩니다: {', '.join(replace_targets)}")

                # 통합 합계 & 파일 선택 미리보기
                total_rows_all = sum(item["parsed"]["reconciliation"]["detail_rows"] for item in parsed_items)
                total_hours_all = sum(item["parsed"]["reconciliation"]["parsed_adj_hours"] for item in parsed_items)
                total_amt_all = sum(item["parsed"]["reconciliation"]["parsed_adj_amount"] for item in parsed_items)

                if len(parsed_items) == 1:
                    sel_preview_item = parsed_items[0]
                else:
                    st.info(
                        f"📦 **일괄 업로드 총계**: {len(parsed_items)}개 파일 · "
                        f"**{total_rows_all:,}건** · 조정 공수 **{total_hours_all:,.2f}h** · "
                        f"조정 합계2 **{total_amt_all:,}원**"
                    )
                    preview_labels = [
                        f"[{it['target_ym'] or '?'}] {it['filename']} ({it['parsed']['reconciliation']['detail_rows']:,}건)"
                        for it in parsed_items
                    ]
                    sel_idx = st.selectbox(
                        "미리보기 파일 선택",
                        options=list(range(len(parsed_items))),
                        format_func=lambda i: preview_labels[i],
                        key="tsf_multi_preview_sel",
                    )
                    sel_preview_item = parsed_items[sel_idx]

                preview_df = build_display_dataframe(
                    pd.DataFrame(sel_preview_item["parsed"]["records"]),
                    include_billing_ym=False,
                )
                st.caption(
                    f"적재 예정 미리보기 · `{sel_preview_item['filename']}` "
                    f"(상위 50건 / 전체 {len(preview_df):,}건 · 작업일 뒤 요일 자동 추가)"
                )
                st.dataframe(
                    preview_df.head(50),
                    use_container_width=True,
                    hide_index=True,
                    height=340,
                    column_config=_build_column_config(list(preview_df.columns)),
                )

                can_save = not invalid_yms and not dup_yms
                btn_label = (
                    f"☁️ {parsed_items[0]['target_ym'] or '해당 월'} 기술지원료 {total_rows_all:,}건 DB 저장"
                    if len(parsed_items) == 1
                    else f"☁️ {len(parsed_items)}개 파일 (총 {total_rows_all:,}건) DB 일괄 저장"
                )
                batch_key = "_".join(it["file_hash"][:8] for it in parsed_items)

                if st.button(
                    btn_label,
                    type="primary",
                    disabled=not can_save,
                    use_container_width=True,
                    key=f"btn_tsf_save_batch_{batch_key}",
                ):
                    progress = st.progress(0, text="DB 일괄 저장을 준비하고 있습니다...")
                    results_summary: List[Dict[str, Any]] = []
                    total_saved_rows = 0
                    all_sb_ok = True
                    any_local_ok = False

                    for step_i, item in enumerate(parsed_items, start=1):
                        ym_val = item["target_ym"]
                        progress.progress(
                            (step_i - 1) / len(parsed_items),
                            text=f"[{step_i}/{len(parsed_items)}] {ym_val} ({item['filename']}) 저장 중...",
                        )
                        rows_to_save = _apply_billing_ym_to_records(item["parsed"]["records"], ym_val)
                        res = db_manager.replace_tech_support_fees_by_month(ym_val, rows_to_save)

                        if res["supabase_synced"]:
                            status_txt = "✅ Supabase + 로컬 저장 완료"
                        elif res["local_saved"]:
                            status_txt = f"⚠️ 로컬만 저장 (Supabase 오류: {res['error'][:80]})"
                            all_sb_ok = False
                        else:
                            status_txt = f"❌ 저장 실패: {res['error'][:80]}"
                            all_sb_ok = False

                        if res["local_saved"]:
                            any_local_ok = True
                        total_saved_rows += int(res["saved_count"])

                        results_summary.append({
                            "파일명": item["filename"],
                            "귀속연월": ym_val,
                            "저장건수": f"{res['saved_count']:,}건",
                            "처리결과": status_txt,
                        })
                        progress.progress(step_i / len(parsed_items), text=f"[{step_i}/{len(parsed_items)}] {ym_val} 완료")

                    if all_sb_ok:
                        summary_msg = f"☁️ **Supabase 클라우드 DB 일괄 저장 완료**: {len(parsed_items)}개 파일, 총 **{total_saved_rows:,}건** 적재되었습니다."
                        st.toast(f"✅ {len(parsed_items)}개 파일 ({total_saved_rows:,}건) DB 저장 완료!", icon="☁️")
                    elif any_local_ok:
                        summary_msg = f"💾 **일부 항목이 로컬 DB에만 저장되었습니다** (총 {total_saved_rows:,}건). 아래 상세 내역을 확인해 주세요."
                    else:
                        summary_msg = "❌ **일괄 저장에 실패했습니다.** 아래 상세 내역을 확인해 주세요."

                    if all_sb_ok or (any_local_ok and total_saved_rows > 0):
                        st.session_state["tsf_uploader_nonce"] = uploader_nonce + 1

                    st.session_state["tsf_last_upload_report"] = {
                        "all_supabase_synced": all_sb_ok,
                        "any_local_saved": any_local_ok,
                        "summary_msg": summary_msg,
                        "details": results_summary,
                    }
                    st.rerun()
