use super::*;

pub(super) async fn save(
    db: &mut PgConnection,
    job: &str,
    w: &Window,
    obs: &Value,
    answer: &Answer,
    spec: &Value,
) -> Result<()> {
    let item = &answer.item;
    let proof = digest(&json!([answer, obs, spec]));
    query("INSERT INTO wrk_outcome(job,item,state,reason,proof) VALUES($1,$2,$3,$4,$5)")
        .bind(job)
        .bind(item)
        .bind(if answer.gap.is_some() {
            "gap"
        } else {
            "candidate"
        })
        .bind(&answer.gap)
        .bind(&proof)
        .execute(&mut *db)
        .await?;
    if let Some(proposal) = &answer.proposal {
        let id = hash(json!([job, item]).to_string());
        query("INSERT INTO wrk_candidate VALUES($1,$2,$3,$4,$5,NULL)")
            .bind(&id)
            .bind(job)
            .bind(item)
            .bind(proposal)
            .bind(digest(spec))
            .execute(&mut *db)
            .await?;
        for (i, role) in w
            .inputs()
            .filter(|(i, r)| *r == "context" || &i.item == item)
        {
            query("INSERT INTO wrk_evidence VALUES($1,$2,$3,$4,$5)")
                .bind(&id)
                .bind(job)
                .bind(&i.item)
                .bind(role)
                .bind(digest(&obs[&i.item]))
                .execute(&mut *db)
                .await?;
        }
        // A second arithmetic check can flag inconsistencies. It never
        // confirms the reader or treats a formula cache as a calculation.
        let raw = &obs[item]["value"]["lexeme"];
        let decision = if let (Some(s), Some(d)) = (raw.as_str(), proposal["decimal"].as_str())
            && let (Some(x), Some(y)) = (scaled(s), scaled(d))
            && x != y
        {
            "disputed"
        } else {
            "unresolved"
        };
        query(
            "INSERT INTO wrk_verdict(id,candidate,reviewer,method,lineage,proof,decision)
            VALUES(uuidv7()::text,$1,'fixed-point', $2,$3,$4,$5)",
        )
        .bind(id)
        .bind(sha("fixed-point/1"))
        .bind(digest(obs))
        .bind(proof)
        .bind(decision)
        .execute(db)
        .await?;
    }
    Ok(())
}

pub(super) fn scaled(value: &str) -> Option<i128> {
    let s = value.trim().replace(',', ".");
    let (a, b) = s.split_once('.').unwrap_or((&s, ""));
    let units = a.parse::<i128>().ok()?.checked_mul(1_000_000_000)?;
    if b.len() > 9 || !b.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let fraction = format!("{b:0<9}").parse::<i128>().ok()?;
    units.checked_add(if a.starts_with('-') {
        -fraction
    } else {
        fraction
    })
}

#[cfg(test)]
mod tests {
    use super::scaled;

    #[test]
    fn scaled_rejects_sign_in_fraction() {
        assert_eq!(scaled("1.-5"), None);
        assert_eq!(scaled("1.+5"), None);
        assert_eq!(scaled("1.5"), Some(1_500_000_000));
        assert_eq!(scaled("-1,25"), Some(-1_250_000_000));
    }
}
