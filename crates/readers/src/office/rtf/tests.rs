use super::*;

#[test]
fn rtf_fcharset204_decodes_cyrillic() -> Result<()> {
    let raw =
        br"{\rtf1\ansi\ansicpg1252{\fonttbl{\f1\fcharset204 X;}}\f1 \'d1\'ec\'e5\'f2\'e0\par}";
    let parts = parse(raw)?;
    assert_eq!(parts[0].records[0]["text"], "Смета");
    Ok(())
}

#[test]
fn rtf_multi_charset_fonttbl_and_unknown_charset_fail_closed() -> Result<()> {
    let raw = br"{\rtf1\ansi\ansicpg1251{\fonttbl{\f0\fcharset0 A;}{\f1\fcharset161 G;}{\f2\fcharset238 E;}{\f3\fcharset128 J;}{\f4\fcharset204 C;}}\f4 \'d2\'e5\'f1\'f2\par}";
    let parts = parse(raw)?;
    assert_eq!(parts[0].records[0]["text"], "Тест");
    let bad = br"{\rtf1\ansi\ansicpg1251{\fonttbl{\f3\fcharset128 J;}}\f3 \'81\par}";
    assert_eq!(
        Error::from_anyhow(&parse(bad).err().unwrap()),
        Some(Error::Unsupported)
    );
    Ok(())
}

#[test]
fn rtf_table_preserves_cells_merges_multiline_and_duplicate_trowd() -> Result<()> {
    let raw = concat!(
        r"{\rtf1\ansi\ansicpg1251 Title\par",
        r"\trowd\irow0\clvmgf\cellx1000\cellx3000",
        r"\pard\intbl A1\par A2\cell\pard\intbl B1\cell",
        r"{\trowd\irow0\clvmgf\cellx1000\cellx3000\row}",
        r"\trowd\irow1\clvmrg\cellx1000\cellx2000\cellx3000",
        r"\pard\intbl \cell\pard\intbl B2\cell\pard\intbl C2\cell",
        r"\trowd\irow1\clvmrg\cellx1000\cellx2000\cellx3000\row",
        r"\pard After\par}",
    );
    let parts = parse(raw.as_bytes())?;
    let recs = &parts[0].records;
    assert_eq!(recs.len(), 4);
    assert_eq!(recs[0]["text"], "Title");
    assert_eq!(recs[1]["kind"], "table_row");
    assert_eq!(recs[1]["table_row"], 0);
    assert_eq!(recs[1]["table_cells"][0]["text"], "A1\nA2");
    assert_eq!(recs[1]["table_cells"][0]["vmerge"], "start");
    assert_eq!(recs[1]["table_cells"][0]["right_x"], 1000);
    assert_eq!(recs[1]["table_cells"][1]["text"], "B1");
    assert_eq!(recs[1]["table_cells"][1]["right_x"], 3000);
    assert_eq!(recs[2]["kind"], "table_row");
    assert_eq!(recs[2]["table_row"], 1);
    assert_eq!(recs[2]["table_cells"][0]["vmerge"], "continue");
    assert_eq!(recs[2]["table_cells"][1]["text"], "B2");
    assert_eq!(recs[2]["table_cells"][2]["text"], "C2");
    assert_eq!(recs[3]["text"], "After");
    Ok(())
}

#[test]
fn rtf_decodes_dashes_hidden_text_and_running_headers() -> Result<()> {
    let raw = concat!(
        r"{\rtf1\ansi\ansicpg1251{\headerr 01-\par}",
        r"{\v Hidden\par}{\v0 Shown\par}",
        r"{\v Hidden2\plain Shown2\par}",
        r"Dash\endash Em\emdash\par}",
    );
    let recs = &parse(raw.as_bytes())?[0].records;
    assert_eq!(recs[0]["kind"], "header");
    assert_eq!(recs[1]["hidden"], true);
    assert!(recs[2].get("hidden").is_none());
    assert!(recs[3].get("hidden").is_none());
    assert_eq!(recs[4]["text"], "Dash\u{2013}Em\u{2014}");
    Ok(())
}

#[test]
fn rtf_edge_cases_nbsp_fallback_header_plain_nested_hidden_cell() -> Result<()> {
    // 1. \~ works under unknown charset and is not eaten by \u fallback.
    let nbsp = br"{\rtf1\ansi\ansicpg1251{\fonttbl{\f3\fcharset128 J;}}\f3 A\~B\par}";
    let recs = &parse(nbsp)?[0].records;
    assert_eq!(recs[0]["text"], "A\u{00A0}B");

    // 2. \u fallback resets at \cell so next cell's first char is preserved.
    let ucell = concat!(
        r"{\rtf1\ansi\ansicpg1251\uc1",
        r"\trowd\cellx1000\cellx2000",
        r"\pard\intbl \u65\cell\pard\intbl B\cell\row}",
    );
    let recs = &parse(ucell.as_bytes())?[0].records;
    assert_eq!(recs[0]["table_cells"][0]["text"], "A");
    assert_eq!(recs[0]["table_cells"][1]["text"], "B");

    // 3. Header without trailing \par flushes separately instead of leaking into body.
    let hdr = br"{\rtf1\ansi\ansicpg1251{\headerr PageHdr}BodyText\par}";
    let recs = &parse(hdr)?[0].records;
    assert_eq!(recs.len(), 2);
    assert_eq!(recs[0]["kind"], "header");
    assert_eq!(recs[0]["text"], "PageHdr");
    assert_eq!(recs[1]["text"], "BodyText");

    // 4. \plain resets encoding to \deff font encoding (or \ansicpg default).
    let plain = br"{\rtf1\ansi\ansicpg1251\deff0{\fonttbl{\f0\fcharset204 C;}{\f1\fcharset0 L;}}\f1\plain \'d2\'e5\'f1\'f2\par}";
    let recs = &parse(plain)?[0].records;
    assert_eq!(recs[0]["text"], "Тест");

    // 5. \nestcell / \nestrow preserve separation and hidden table cells carry hidden=true.
    let nested = concat!(
        r"{\rtf1\ansi\ansicpg1251",
        r"\trowd\cellx1000\cellx2000",
        r"\pard\intbl X\nestcell Y\nestrow Z\cell",
        r"\pard\intbl {\v Secret}\cell\row}",
    );
    let recs = &parse(nested.as_bytes())?[0].records;
    assert_eq!(recs[0]["table_cells"][0]["text"], "X\tY\nZ");
    assert_eq!(recs[0]["table_cells"][1]["text"], "Secret");
    assert_eq!(recs[0]["table_cells"][1]["hidden"], true);

    // 6. Standard Word metadata destinations without \* are skipped.
    let meta = br"{\rtf1\ansi\ansicpg1251{\listoverridetable junk}{\rsidtbl junk}{\themedata junk}{\latentstyles junk}Real\par}";
    let recs = &parse(meta)?[0].records;
    assert_eq!(recs.len(), 1);
    assert_eq!(recs[0]["text"], "Real");

    // 7. Unpaired surrogate in \u does not abort the entire document.
    let surr = br"{\rtf1\ansi\ansicpg1251\uc0 \u55296 ok\par}";
    let recs = &parse(surr)?[0].records;
    assert!(recs[0]["text"].as_str().unwrap().ends_with("ok"));
    Ok(())
}
