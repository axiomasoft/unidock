use super::*;

#[test]
fn confusable_key_and_code_tokens_handle_mixed_alphabets() {
    assert_eq!(confusable_key("6ОО×400"), "600x400");
    assert_eq!(
        confusable_key("ФЕР\u{2013}01-01-001-01"),
        "фep-01-01-001-01"
    );
    let codes = extract_code_tokens("Позиция ФЕР-01-01-001-01 и блок 6ОО×400 мм");
    assert!(
        codes.iter().any(|c| c == "фep-01-01-001-01"),
        "codes={codes:?}"
    );
    assert!(codes.iter().any(|c| c == "600x400"), "codes={codes:?}");
}

#[test]
fn si_normalization_matches_range_with_mm_query() {
    let range_items = extract_numbers_with_si("Диапазон 1,0..1,5 м");
    assert!(!range_items.is_empty());
    let (_, r_si) = &range_items[0];
    assert_eq!(r_si.si_dimension, "length");
    assert_eq!(r_si.si_range_low, "1");
    assert_eq!(r_si.si_range_high, "1.5");
    assert_eq!(r_si.si_value, "1.25");

    let query_items = extract_numbers_with_si("1200 мм");
    assert_eq!(query_items.len(), 1);
    let (_, q_si) = &query_items[0];
    assert_eq!(q_si.si_dimension, "length");
    assert_eq!(q_si.si_value, "1.2");
    assert_eq!(q_si.si_scale_factor, "0.001");
    assert_eq!(
        cmp_decimal(&r_si.si_range_low, &q_si.si_value),
        std::cmp::Ordering::Less
    );
    assert_eq!(
        cmp_decimal(&q_si.si_value, &r_si.si_range_high),
        std::cmp::Ordering::Less
    );

    // Homoglyph dimension tuple `6ОО×400 мм` yields `[0.6, 0.4]` in meters.
    let dims = extract_numbers_with_si("6ОО×400 мм");
    assert!(
        dims.iter().any(|(_, s)| {
            s.dim_tuple_si.as_deref() == Some(&["0.6".to_owned(), "0.4".to_owned()])
        }),
        "dims={dims:?}"
    );
}

#[test]
fn scale_pow10_is_exact() {
    assert_eq!(scale_pow10("1200", -3), "1.2");
    assert_eq!(scale_pow10("1.25", 3), "1250");
    assert_eq!(scale_pow10("0.000", -3), "0");
    assert_eq!(scale_pow10("-500", -3), "-0.5");
}
