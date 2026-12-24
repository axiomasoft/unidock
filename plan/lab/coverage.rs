// Отчёт 08, строки 449–496. Оригинальный алгоритм и отдельный контроль входов.
type Span = (u32, u32); // включительный 1-based интервал [start, end]

fn normalize(mut spans: Vec<Span>) -> Vec<Span> {
    spans.retain(|&(a, b)| a <= b);
    spans.sort_unstable();
    let mut merged: Vec<Span> = Vec::new();
    for (a, b) in spans {
        if let Some(last) = merged.last_mut() {
            if a <= last.1.saturating_add(1) {
                last.1 = last.1.max(b);
                continue;
            }
        }
        merged.push((a, b));
    }
    merged
}

fn subtract_intervals(universe: Vec<Span>, covered: Vec<Span>) -> Vec<Span> {
    let u = normalize(universe);
    let c = normalize(covered);
    let mut gaps = Vec::new();
    let mut j = 0;
    for (ua, ub) in u {
        let mut cur = Some(ua);
        while j < c.len() && c[j].1 < ua {
            j += 1;
        }
        let mut k = j;
        while let Some(pos) = cur {
            if pos > ub || k >= c.len() || c[k].0 > ub {
                break;
            }
            let (ca, cb) = c[k];
            if ca > pos {
                gaps.push((pos, ub.min(ca - 1)));
            }
            cur = cb.checked_add(1).map(|next| pos.max(next));
            k += 1;
        }
        if let Some(pos) = cur {
            if pos <= ub {
                gaps.push((pos, ub));
            }
        }
    }
    gaps
}

#[derive(Debug, PartialEq)]
enum GapError {
    UnknownInventory,
    InvalidRange,
    OutsideInventory,
}

// None означает, что полнота описи пока не подтверждена.
// Some(vec![]) допустимо только при независимо подтверждённой пустой описи.
fn remaining(inventory: Option<Vec<Span>>, accepted: Vec<Span>) -> Result<Vec<Span>, GapError> {
    let expected = inventory.ok_or(GapError::UnknownInventory)?;
    if expected
        .iter()
        .chain(&accepted)
        .any(|&(a, b)| a == 0 || a > b)
    {
        return Err(GapError::InvalidRange);
    }
    if !subtract_intervals(accepted.clone(), expected.clone()).is_empty() {
        return Err(GapError::OutsideInventory);
    }
    Ok(subtract_intervals(expected, accepted))
}

#[test]
fn unknown_is_not_empty() {
    assert_eq!(remaining(None, vec![]), Err(GapError::UnknownInventory));
    assert_eq!(remaining(Some(vec![]), vec![]), Ok(vec![]));
}

#[test]
fn invalid_ranges_must_not_look_complete() {
    assert!(subtract_intervals(vec![(7, 1)], vec![]).is_empty());
    assert_eq!(
        remaining(Some(vec![(7, 1)]), vec![]),
        Err(GapError::InvalidRange)
    );
    assert_eq!(
        remaining(Some(vec![(1, 7)]), vec![(0, 3)]),
        Err(GapError::InvalidRange)
    );
    assert_eq!(
        remaining(Some(vec![(1, 4), (6, 8)]), vec![(1, 8)]),
        Err(GapError::OutsideInventory)
    );
}

#[test]
fn pdf_restart_keeps_stages_separate() {
    // 12 ожидают, 7 прерваны на OCR, 317 не подтверждена при записи.
    let stored = vec![(1, 316), (318, 481)];
    let missing = remaining(Some(vec![(1, 500)]), stored.clone()).unwrap();
    assert_eq!(missing, [(317, 317), (482, 500)]);
    assert_eq!(missing.iter().map(|(a, b)| b - a + 1).sum::<u32>(), 20);
    // Из 480 прочитанных 15 ещё ждут визуальной сверки.
    let reviewed = vec![(16, 316), (318, 481)];
    assert_eq!(remaining(Some(stored), reviewed), Ok(vec![(1, 15)]));
}

#[test]
fn overlapping_windows() {
    let clean = vec![(89_041, 120_000), (1, 41_999), (42_081, 89_026), (1, 10)];
    assert_eq!(
        remaining(Some(vec![(1, 120_000)]), clean),
        Ok(vec![(42_000, 42_080), (89_027, 89_040)])
    );
}

#[test]
fn maximal_endpoint() {
    assert_eq!(
        remaining(Some(vec![(1, u32::MAX)]), vec![(2, u32::MAX)]),
        Ok(vec![(1, 1)])
    );
}

#[test]
fn all_pairs_of_eight_points() {
    let points = |mask: u32| {
        (1..=8u32)
            .filter(|x| mask & (1 << (x - 1)) != 0)
            .map(|x| (x, x))
            .collect::<Vec<Span>>()
    };
    for i in 0..256 {
        for j in 0..256 {
            let gaps = subtract_intervals(points(i), points(j));
            let got: Vec<_> = gaps.iter().flat_map(|&(a, b)| a..=b).collect();
            let want: Vec<_> = points(i & !j).iter().map(|p| p.0).collect();
            assert_eq!(got, want);
            assert!(gaps.windows(2).all(|w| w[0].1 + 1 < w[1].0));
        }
    }
}
