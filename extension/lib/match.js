// Pure helpers: no DOM, no chrome.*. Loaded by the service worker
// (importScripts), injected next to the ATS fillers, and required by the
// node tests, hence the plain-script shape instead of an ES module.
(function (root) {
  const SYNONYMS = [
    [/\bauthorised\b/g, 'authorized'],
    [/\bauthorisation\b/g, 'authorization'],
    [/\bvisa sponsorship\b/g, 'sponsorship'],
    [/\bimmigration sponsorship\b/g, 'sponsorship'],
    [/\bu s( a)?\b/g, 'us'],
    [/\bunited states( of america)?\b/g, 'us'],
    [/\bcv\b/g, 'resume'],
  ];

  function normalise(text) {
    let s = String(text == null ? '' : text).toLowerCase()
      .replace(/['’]/g, '')
      .replace(/[^\p{L}\p{N}]+/gu, ' ')
      .trim();
    for (const [re, to] of SYNONYMS) s = s.replace(re, to);
    return s.replace(/\s+/g, ' ').trim();
  }

  // Greenhouse's own field names come first, they never change between boards.
  const BY_NAME = {
    first_name: 'first_name', last_name: 'last_name', preferred_name: 'preferred_name',
    email: 'email', phone: 'phone', candidate_location: 'location', 'candidate-location': 'location',
    resume: 'resume', cover_letter: 'cover_letter',
    gender: 'gender', race: 'race', hispanic_ethnicity: 'hispanic',
    veteran_status: 'veteran', disability_status: 'disability',
    // The phone field's country picker.
    country: 'phone_country',
    // Ashby's system fields.
    _systemfield_name: 'full_name', _systemfield_email: 'email',
    _systemfield_resume: 'resume', _systemfield_location: 'location',
    // Workable's.
    firstname: 'first_name', lastname: 'last_name', address: 'location',
  };

  // Order matters: "require sponsorship to work" must not read as authorization.
  // A null key leaves the question to a saved answer or the server.
  const BY_LABEL = [
    // Not "How did you hear about us? (LinkedIn, Indeed...)": that asks where, not for the profile link.
    [/^(?!.*\b(hear|heard|find out|learn about|source|referr\w*)\b).*linkedin/, 'linkedin'],
    [/github/, 'github'],
    // "Authorized to work without sponsorship?" asks the opposite of "needs sponsorship".
    [/without (\w+ ){0,3}sponsor/, null],
    [/sponsor/, 'sponsorship'],
    // The salary earned now, or a range offered, is not the expectation.
    [/\b(current|present|previous|last|most recent) (\w+ )?(salary|compensation|pay)\b|\bsalary range\b/, null],
    // The start date of a past job is not a notice period.
    [/\bstart date (of|at|in) (your )?(last|current|previous|most recent|former)\b/, null],
    [/authorized to work|work authorization|eligible to work|right to work|legally (able|permitted) to work/, 'work_auth'],
    [/salary|compensation expectation|(expected|desired) (annual |yearly |base )?(pay|compensation)|salario|sueldo|expectativa (económica|salarial)|salaire|prétentions? salariales?|gehalt|gehaltsvorstellung|stipendio|\bral\b|salário|pretensão salarial|loon|salarisindicatie|wynagrodzeni/, 'salary'],
    // Not an education or job entry's "Start date month" (Greenhouse).
    [/notice period|earliest .*start|when can you start|available to start|start date(?! (month|year|day))/, 'notice'],
    [/preferred (first )?name/, 'preferred_name'],
    [/^(legal )?first name$/, 'first_name'],
    [/^(legal )?(last name|surname|family name)$/, 'last_name'],
    [/^cover letter$/, 'cover_letter'],
    [/^(personal |other )?(website|portfolio|blog)( url| link)?$|^website blog or portfolio$/, 'website'],
    // Anywhere in the label: "I identify my gender as", "What is your ethnicity?".
    // "Sex" only as the whole question or plainly about it, never "sexual".
    [/\bgender\b|^(what is your |your |legal )?sex$|\bsex (assigned|at birth)\b|(^| )מגדר( |$)|^מין$/, 'gender'],
    [/hispanic|latino/, 'hispanic'],
    [/\b(race|ethnicity|ethnicities|ethnic (origin|background|group))\b/, 'race'],
    // "Armed forces", not "military service": in Israel that is an ordinary question.
    [/\bveteran\b|\bserved in the (\w+ )?armed forces\b/, 'veteran'],
    // "Impairment of independence" is an auditor's conflict question, not EEO.
    [/\bdisability\b|^(?!.*\b(independence|objectivity|audit|auditor)\b).*\bimpairment\b|\blong term (health )?condition\b|(^| )מוגבלות( |$)/, 'disability'],
    // Contact fields by label alone, for forms whose field names mean nothing.
    // Anchored, so a custom question that mentions an email is left alone.
    // Also in French, Spanish, Italian, Portuguese, German, Dutch, Polish
    // and the Nordic languages, as SmartRecruiters and Breezy forms come.
    // Workday: "Given Name(s) - Latin Script", beside the same name in the local script.
    [/^(legal )?(first|given) names?( s)?( latin script)?$|^forename$|^(vorname|voornaam|prénom|prenom|nombre|nome|imię|förnamn|fornavn|etunimi)$/, 'first_name'],
    [/^(legal )?(last|family) names?( s)?( latin script)?$|^surname$|^(nachname|achternaam|apellidos?|nom( de famille)?|cognome|sobrenome|nazwisko|efternamn|efternavn|sukunimi)$/, 'last_name'],
    [/^(your |full |full legal |legal )?name$|^name surname$|^first and last name$|^(volledige naam|vollständiger name|vor und nachname|nom complet|nom et prénom|nombre completo|nombre y apellidos?|nome completo|nome e cognome|imię i nazwisko)$/, 'full_name'],
    [/^(your |votre |confirm (your )?|confirmez (votre )?)?e ?mail( address| adresse| adres)?$|^e ?mailadres$|^(adresse|endereço de|indirizzo) e ?mail$|^(correo|correo electrónico|courriel)$/, 'email'],
    [/^(your )?(mobile |cell |contact )?(phone|telephone|mobile|telefon|telefonnummer|handynummer|telefoonnummer|téléphone|teléfono|telefone|telefono|cellulare|celular|móvil|portable)( number)?$|^(numéro de téléphone|número de teléfono|número de telefone|numero di telefono|numer telefonu)$/, 'phone'],
    [/^(current )?(location|city)( city)?$|^where are you (currently )?(based|located)$|^(ville|ciudad|città|cidade|stadt|wohnort|plaats|woonplaats|localisation|ubicación|miasto)$/, 'location'],
    [/^country( of residence)?$|^(pays|país|paese|land|kraj)$/, 'country'],
    // Hebrew forms (Experis, Comeet and Israeli career sites).
    [/^שם פרטי$/, 'first_name'],
    [/^שם משפחה$/, 'last_name'],
    [/^שם( מלא)?$/, 'full_name'],
    [/^(מייל|אימייל|דוא ?ל|דואר אלקטרוני|כתובת (מייל|אימייל|דוא ?ל))$/, 'email'],
    [/^(נייד|טלפון|טלפון נייד|פלאפון|מספר (טלפון|נייד|פלאפון))$/, 'phone'],
    // A phone number split in two (Workday): its country code on its own.
    [/^(country )?(phone|telephone|dialing|calling) (country )?code$|^country (phone|dialing|calling) code$/, 'phone_code'],
    [/^phone (device )?type$|^type of phone( number)?$/, 'phone_type'],
    [/^(עיר|עיר מגורים|מקום מגורים)$/, 'location'],
    [/לינקדאין/, 'linkedin'],
  ];

  // The HTML autocomplete tokens a form may set, whatever its language.
  const BY_AUTOCOMPLETE = {
    'given-name': 'first_name', 'family-name': 'last_name', name: 'full_name', email: 'email', tel: 'phone', 'tel-national': 'phone', 'country-name': 'country',
  };

  // Never sent to an AI provider: the user sets these or they stay blank.
  const EEO = new Set(['gender', 'race', 'hispanic', 'veteran', 'disability']);

  function classify(field) {
    if (BY_NAME[field.name]) return BY_NAME[field.name];
    // Ashby types its phone questions, whatever the label says ("Móvil").
    if (field.type === 'phone') return 'phone';
    if (BY_AUTOCOMPLETE[field.autocomplete]) return BY_AUTOCOMPLETE[field.autocomplete];
    const label = normalise(field.label);
    // Only a file input takes the CV: "Tell us about your resume" is a question.
    if (field.type === 'file') return /cover letter|motivati|lettre/.test(label) ? 'cover_letter' : /resume|résumé|\bcv\b|curr[ií]cul|lebenslauf|קורות חיים|קו ?ח/.test(label) ? 'resume' : null;
    for (const [re, key] of BY_LABEL) if (re.test(label)) return key;
    // An email or phone input labelled in a language the rules above miss.
    if (/refer|recommend|manager|emergency/.test(label)) return null;
    if (field.type === 'email') return 'email';
    if (field.type === 'tel') return 'phone';
    return null;
  }

  const blank = (v) => (v == null || String(v).trim() === '' ? undefined : String(v));
  const yesNo = (b) => (b === true ? 'Yes' : b === false ? 'No' : undefined);

  function countryOf(location) {
    const parts = String(location || '').split(',').map((s) => s.trim()).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : undefined;
  }

  // Calling codes for a number split in two: the country goes in its own
  // dropdown, the rest in the number box. Longest code first, so +972 is
  // never read as +97. shortcut: the common countries only, add as forms need.
  const CALLING = [['972', 'Israel'], ['971', 'United Arab Emirates'], ['353', 'Ireland'], ['351', 'Portugal'], ['380', 'Ukraine'],
    ['420', 'Czech Republic'], ['48', 'Poland'], ['49', 'Germany'], ['44', 'United Kingdom'], ['41', 'Switzerland'], ['39', 'Italy'],
    ['34', 'Spain'], ['33', 'France'], ['32', 'Belgium'], ['31', 'Netherlands'], ['30', 'Greece'], ['46', 'Sweden'], ['47', 'Norway'],
    ['45', 'Denmark'], ['43', 'Austria'], ['40', 'Romania'], ['91', 'India'], ['86', 'China'], ['81', 'Japan'], ['82', 'South Korea'],
    ['65', 'Singapore'], ['61', 'Australia'], ['64', 'New Zealand'], ['55', 'Brazil'], ['52', 'Mexico'], ['54', 'Argentina'],
    ['27', 'South Africa'], ['7', 'Russia'], ['1', 'United States']].sort((a, b) => b[0].length - a[0].length);
  const callingOf = (phone) => { const d = String(phone || '').trim(); return d.startsWith('+') ? CALLING.find(([code]) => d.replace(/\D/g, '').startsWith(code)) : undefined; };
  const callingCountry = (phone) => (callingOf(phone) || [])[1];
  // The number without its country code, for the box beside a code dropdown:
  // "+972 58-785-8580" is "587858580". A number without a + is left as typed.
  function nationalNumber(phone) {
    const hit = callingOf(phone);
    return hit ? String(phone).replace(/\D/g, '').slice(hit[0].length).replace(/^0+/, '') : phone;
  }

  function workAuth(work, job) {
    const mine = (work.authorized_countries || []).map((c) => c.toUpperCase());
    const theirs = String((job && job.country) || '').split(',').map((c) => c.trim().toUpperCase()).filter(Boolean);
    if (!mine.length || !theirs.length) return undefined;
    if (theirs.every((c) => mine.includes(c))) return 'Yes';
    if (!theirs.some((c) => mine.includes(c))) return 'No';
    return undefined;
  }

  // workAuth answers for the job's country. "Authorized to work in the United
  // Kingdom?" on an Israeli job asks about another one: the server reads that
  // country from the question (ai_answers.draft). True when the question names
  // no place, says "this country", or names the job's country.
  function asksJobCountry(label, job) {
    // "now or in the future" names a time, not a place.
    const where = (normalise(label).replace(/\bin the future\b/g, '').match(/\bin (.+)$/) || [])[1];
    if (!where || /\b(this|the|that|your) (country|location|role|position|job)\b|\bwhere\b/.test(where)) return true;
    return String((job && job.country) || '').split(',').some((c) => {
      try {
        return (' ' + where + ' ').includes(' ' + normalise(new Intl.DisplayNames(['en'], { type: 'region' }).of(c.trim().toUpperCase())) + ' ');
      } catch { return false; }
    });
  }

  function profileValue(key, profile, job) {
    const c = profile.contact || {}, l = profile.links || {}, w = profile.work || {}, e = profile.eeo || {};
    switch (key) {
      case 'first_name': case 'preferred_name': return blank(c.first_name);
      case 'last_name': return blank(c.last_name);
      case 'full_name': return blank(`${c.first_name || ''} ${c.last_name || ''}`.trim());
      case 'email': return blank(c.email);
      case 'phone': return blank(c.phone);
      case 'location': return blank(c.location);
      case 'country': return countryOf(c.location);
      // The phone's own code first: +972 with a Berlin address is still Israel.
      case 'phone_country': case 'phone_code': return callingCountry(c.phone) || countryOf(c.location);
      case 'phone_type': return blank(c.phone) && 'Mobile';
      case 'linkedin': return blank(l.linkedin);
      case 'github': return blank(l.github);
      case 'website': return blank(l.website);
      case 'salary': return blank(w.salary);
      case 'notice': return blank(w.notice_period);
      // Needed only where the user isn't authorized: an Israeli on an Israeli job says No.
      case 'sponsorship': {
        if (w.needs_sponsorship !== true) return yesNo(w.needs_sponsorship);
        const auth = workAuth(w, job);
        return auth === 'Yes' ? 'No' : auth === 'No' ? 'Yes' : undefined;
      }
      case 'work_auth': return workAuth(w, job);
      case 'gender': case 'race': case 'veteran': case 'disability': return blank(e[key]);
      case 'hispanic': {
        const race = blank(e.race);
        if (!race) return undefined;
        if (normalise(race) === 'decline') return 'decline';
        return /hispanic|latin/.test(normalise(race)) ? 'Yes' : 'No';
      }
      default: return undefined;
    }
  }

  // Words that change the phrasing of a question but not what it asks.
  const FILLER = new Set('a an the please currently legally now ever any your do does are is be to of in on for and or at this that'.split(' '));

  function sameQuestion(a, b) {
    const A = new Set(a.split(' ')), B = new Set(b.split(' '));
    for (const w of A) if (!B.has(w) && !FILLER.has(w)) return false;
    for (const w of B) if (!A.has(w) && !FILLER.has(w)) return false;
    return true;
  }

  // Same normalised text, or the same words give or take filler. A company
  // name is never filler, so "worked for Figma" does not answer "worked
  // for Airbnb".
  function findAnswer(question, answers, jobId) {
    const q = normalise(question);
    if (!q) return undefined;
    // An answer tied to a job ("why do you want to work here?") fills that
    // job only; it names the company it was written for.
    const usable = (answers || []).filter((a) => blank(a.answer) !== undefined && (!a.job_id || a.job_id === jobId));
    const exact = usable.find((a) => normalise(a.question) === q);
    if (exact) return String(exact.answer);
    const near = usable.find((a) => sameQuestion(q, normalise(a.question)));
    return near ? String(near.answer) : undefined;
  }

  const DECLINE = /decline|dont wish|do not wish|prefer not|choose not|rather not|not to (answer|disclose|say|self identify)|(dont|do not) want to (answer|disclose|say)/;

  // Index of the option that says what `answer` says, or -1. A loose match
  // that fits two options is no match: "protected veteran" is in both "I am
  // a protected veteran" and "I am not a protected veteran".
  function pickOption(options, answer) {
    const want = normalise(answer);
    if (!want) return -1;
    const opts = options.map(normalise);
    const only = (test) => {
      const hits = opts.map((o, i) => (test(o) ? i : -1)).filter((i) => i >= 0);
      return hits.length === 1 ? hits[0] : -1;
    };
    if (want === 'decline') return opts.findIndex((o) => DECLINE.test(o));
    const exact = opts.indexOf(want);
    if (exact >= 0) return exact;
    if (want === 'yes' || want === 'no') return only((o) => o.split(' ')[0] === want);
    // A phone country list: "United States +1", next to "United States Minor Outlying Islands +1" or "U.S. Virgin Islands +1".
    const coded = only((o) => o.replace(/( \d+)+$/, '') === want);
    if (coded >= 0) return coded;
    const start = only((o) => o.startsWith(want + ' ') || want.startsWith(o + ' '));
    return start >= 0 ? start : only((o) => (' ' + o + ' ').includes(' ' + want + ' '));
  }

  // What a number box can take: "$50,000" as "50000", "1.234,5" as "1234.5",
  // "2,5" as "2.5". undefined when it is not one number ("30 days").
  function numberValue(value) {
    const s = String(value == null ? '' : value).replace(/[\s\p{Sc}]/gu, '');
    if (/^-?\d{1,3}(,\d{3})+(\.\d+)?$/.test(s)) return s.replace(/,/g, '');
    if (/^-?\d{1,3}(\.\d{3})+(,\d+)?$/.test(s)) return s.replace(/\./g, '').replace(',', '.');
    return /^-?\d+([.,]\d+)?$/.test(s) ? s.replace(',', '.') : undefined;
  }

  // Ashby number and date inputs take nothing else, so "30 days" into a
  // number field is a missing answer rather than a failed application. The
  // only file we have is the CV, and that is planned before this.
  function fitsType(field, value) {
    if (field.type === 'file') return false;
    if (field.type === 'number') return numberValue(value) !== undefined;
    if (field.type === 'date') return !Number.isNaN(Date.parse(value));
    return true;
  }

  const CITY = /^(current )?city$|^(ville|ciudad|città|cidade|stadt|plaats|woonplaats|miasto|עיר)$/;

  // fields: [{name, label, required, type, options}] as an ATS filler reads
  // them. Returns what to type where, and the required ones nobody answered.
  function planFill(fields, profile, job) {
    const fills = [], missing = [];
    // A form with its own country code dropdown wants the number without one.
    const split = fields.some((f) => classify(f) === 'phone_code');
    for (const f of fields) {
      const key = classify(f);
      if (key === 'resume') { fills.push({ ...f, key, value: 'cv' }); continue; }
      if (key === 'cover_letter') { if (f.required) missing.push({ ...f, key }); continue; }
      // Any other file, or a Workable section (education, experience), is
      // nothing a saved answer can fill in.
      if (f.type === 'file' || f.type === 'group') { if (f.required) missing.push({ ...f, key }); continue; }
      const fits = (v) => v !== undefined && !(f.options && f.options.length && pickOption(f.options, v) < 0) && fitsType(f, v);
      // A profile value the field cannot take ("30 days" against a notice
      // period list or a start date) gives way to a saved answer for this
      // exact question.
      let value = key ? profileValue(key, profile, job) : undefined;
      if ((key === 'work_auth' || key === 'sponsorship') && !asksJobCountry(f.label, job)) value = undefined;
      if (key === 'phone' && split && value) value = nationalNumber(value);
      // A box for the city alone (Workday's beside Country and Postal Code) gets "Tel Aviv", not "Tel Aviv, Israel".
      if (key === 'location' && value && f.type !== 'combobox' && CITY.test(normalise(f.label))) value = value.split(',')[0].trim();
      if (!fits(value)) value = findAnswer(f.label, profile.answers, job && job.id);
      if (!fits(value)) value = undefined;
      // Full automatic or Auto-apply mode: a required demographic question
      // with no saved answer takes the form's own "I don't wish to answer",
      // so the form can be sent. Never an invented answer.
      if (value === undefined && f.required && unattended(profile) && isEeo({ ...f, key }) && f.options && pickOption(f.options, 'decline') >= 0) value = 'decline';
      if (value === undefined) { if (f.required) missing.push({ ...f, key }); continue; }
      fills.push({ ...f, key, value });
    }
    return { fills, missing };
  }

  // Equal-opportunity questions with no profile key: age, religion, marital
  // status, caste, Indigenous identity, neurodivergence, first-generation
  // and socioeconomic background, in English and Hebrew. Narrow on purpose:
  // "nationality" and "citizenship" are about work permits and stay out.
  const OTHER_EEO = new RegExp([
    String.raw`\b(date of birth|birth date|your age|age range|age group|over 40|over the age of 40)\b|^age$`,
    String.raw`\b(religion|religious|belief|faith)\b`,
    String.raw`\bmarital( status)?\b|\bmarried\b`,
    String.raw`\bcaste\b`,
    String.raw`\b(indigenous|aboriginal|first nations|torres strait|metis|inuit)\b`,
    String.raw`\bneuro ?divergen`,
    String.raw`\bfirst (generation|in (your|my) family)\b`,
    String.raw`\bsocio ?economic\b|\bparents? (occupation|education)\b|\bfree school meals\b`,
    String.raw`(^| )(גיל|תאריך לידה|דת|מצב משפחתי)( |$)`,
  ].join('|'));

  // Demographic questions are answered only from what the user set, never
  // by AI. Some have no profile key to map to; their wording marks them.
  function isEeo(field) {
    // A reader may know from the form itself (Greenhouse's demographic survey).
    return field.eeo === true || EEO.has(field.key || classify(field))
      // "lgbt" anywhere: "2SLGBTQIA+" has no word break before it.
      || /\b(sexual orientation|transgender|queer|pronouns?)\b|lgbt/.test(normalise(field.label))
      || OTHER_EEO.test(normalise(field.label));
  }

  // The user isn't checking each form before it goes: Fill application on
  // Full automatic, or Auto-apply mode's own runs.
  const unattended = (profile) => !!profile && !!profile.settings && (profile.settings.fill === 'full' || profile.settings.mode === 'auto');

  // Consent, terms and privacy wording, in English and Hebrew.
  // "certify", not "certif": "Do you hold a PMP certification?" is a question about the applicant.
  const isStatement = (text) => /privacy|policy|acknowledg|consent|terms|\bcertify\b|agree|attest|\bi understand\b|\bi have read\b|confirm (that )?(i have read|(the |all |my )?(information|details|above|statements?|answers))\b|מדיניות|פרטיות|מאשר|מסכים|תנאי/i.test(text);

  // What a required box or agreement gets so the form can be sent, or
  // undefined. A lone box, or a group of one ("I agree"), is ticked when it
  // is a consent statement: a box that claims a fact ("I am authorized to
  // work in the US", "I have 5+ years of React") stays for the profile or
  // the user. A required yes/no agreement is answered Yes,
  // except an opt-in to marketing or a talent pool, which is answered No:
  // either answer lets it through.
  const OPT_IN = /newsletter|marketing|talent (pool|community|network)|future (opportunit|role|position|vacanc|job)|other (role|position|opportunit|job)|keep (me|my|your)|job alerts?|updates|promotional|text messages|sms/i;
  function mustAnswer(field) {
    const options = field.options || [];
    if (!field.required || isEeo(field)) return undefined;
    if (field.type === 'checkbox' && options.length <= 1) {
      return isStatement([field.label, ...options].join(' ')) && !OPT_IN.test(field.label) ? (options[0] || 'Yes') : undefined;
    }
    const yesNo = options.length === 2 && pickOption(options, 'Yes') >= 0 && pickOption(options, 'No') >= 0;
    if (yesNo && isStatement(field.label)) return OPT_IN.test(field.label) ? 'No' : 'Yes';
    return undefined;
  }

  // The questions an AI may suggest an answer for, on a form the user
  // checks before it is sent: the required ones nothing answered, and an
  // optional Yes/No radio question nothing is picked in yet. Comeet's
  // screening questions ("Can you work from the Netanya office?") are often
  // optional, and left blank they read as a no. Other optional questions
  // are often follow-ups ("If you picked Trauma above, how many hours"),
  // so they stay blank. Never a file, a demographic question or a checkbox
  // that consents to something: the user ticks those.
  function suggestable(fields, plan) {
    const planned = new Set([...plan.fills, ...plan.missing].map((f) => f.name));
    const starts = (f, words) => (f.options || []).some((o) => words.includes(normalise(o).split(' ')[0]));
    const open = fields.filter((f) => !planned.has(f.name) && f.type === 'radio' && starts(f, ['yes', 'כן']) && starts(f, ['no', 'לא'])
      && !f.checked && !isStatement(f.label));
    return [...plan.missing, ...open].filter((f) => f.type !== 'file' && !isEeo(f)
      && !(f.type === 'checkbox' && (!(f.options || []).length || isStatement([f.label, ...f.options].join(' ')))));
  }

  function sameDay(a, b) {
    return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  }

  // Applications that went out: sent is the user's own Submit on the site, unconfirmed.
  const WENT_OUT = ['submitted', 'unconfirmed', 'sent'];

  function appliedToday(history, now) {
    const today = new Date(now);
    return (history || []).filter((h) => (h.status === 'submitted' || h.status === 'sent') && sameDay(new Date(h.at), today)).length;
  }

  function isBlocked(domain, blocked) {
    const d = String(domain || '').toLowerCase();
    return (blocked || []).some((b) => {
      const x = String(b).toLowerCase().replace(/^www\./, '');
      return x && (d === x || d.endsWith('.' + x));
    });
  }

  const OPT_OUT = 'employer opted out';

  // Why a job should not be applied to, or null. ctx: {history, guardrails,
  // now, retrySkipped, minMatch}. retrySkipped is for queue mode, where the
  // user approved the job and may since have added the missing answer.
  function screenJob(job, ctx) {
    const g = ctx.guardrails || {};
    const history = ctx.history || [];
    const mine = history.filter((h) => h.job_id === job.id);
    // Submission unconfirmed and the user's own send count too: never retried (contract R5).
    if (mine.some((h) => WENT_OUT.includes(h.status))) return 'already applied';
    if (!ctx.retrySkipped && mine.length) return 'already tried';
    if (isBlocked(job.company_domain, g.blocked_companies)) return 'blocked company';
    // The posting asks AI agents or automated tools not to apply (api/listing_text.py).
    if (job.automation_opt_out) return OPT_OUT;
    const days = g.one_per_company_days;
    if (days > 0) {
      const since = ctx.now - days * 864e5;
      // History rows carry company_domain (the server adds the board's); company is a name.
      const recent = !!job.company_domain && history.some((h) => WENT_OUT.includes(h.status) && h.company_domain === job.company_domain
        && Date.parse(h.at) >= since);
      if (recent) return 'applied to this company recently';
    }
    if (ctx.minMatch != null && (job.match_score || 0) < ctx.minMatch) return 'below your minimum match';
    return null;
  }

  // Jobs that pass screenJob, at most one per company when the user limits that.
  function pickJobs(jobs, ctx) {
    const seen = new Set();
    const perCompany = (ctx.guardrails || {}).one_per_company_days > 0;
    return jobs.filter((j) => {
      if (screenJob(j, ctx)) return false;
      if (perCompany && seen.has(j.company_domain)) return false;
      seen.add(j.company_domain);
      return true;
    });
  }

  // Automatic mode: the queued jobs first, then picked candidates that are
  // not queued already, still one per company when the user limits that.
  function withQueued(queued, picked, guardrails) {
    const ids = new Set(queued.map((j) => j.id));
    const companies = new Set(queued.map((j) => j.company_domain));
    const perCompany = (guardrails || {}).one_per_company_days > 0;
    return [...queued, ...picked.filter((j) => !ids.has(j.id) && !(perCompany && companies.has(j.company_domain)))];
  }

  // How many more applications this run may send.
  function budget(usage, history, guardrails, now, perRun) {
    let left = Math.min(usage.remaining, perRun);
    const daily = (guardrails || {}).daily_limit;
    if (daily != null) left = Math.min(left, daily - appliedToday(history, now));
    return Math.max(0, left);
  }

  // Whether Fill application goes on to submit the form it filled. Full
  // automatic does, on Basic and Pro, once nothing is left for the user.
  // null: submit. '': Half automatic, fill only. Otherwise the reason it
  // stopped, for reasonText. screened is screenJob's reason for the job.
  // application: false when the form shows no sign of being a job
  // application (generic.js submitInfo): never sent, in any mode.
  function autoSubmit({ fill, plan, submit, application, missing, errors, remaining, screened }) {
    if (submit && application === false) return 'not an application form';
    // Half automatic says so too; the user still decides.
    if (fill !== 'full') return screened === OPT_OUT ? OPT_OUT : '';
    if (plan !== 'basic' && plan !== 'pro') return 'full automatic needs a paid plan';
    // A question left is what the user can act on, also on a wizard's page before its Submit.
    if ((missing || []).length || (errors || []).length) return 'needs input';
    if (!submit) return 'no submit button';
    if (remaining != null && remaining <= 0) return 'limit reached';
    return screened || null;
  }

  // autoSubmit's answer as the short code the Filled record keeps, so the
  // server and the owner see why a fill wasn't submitted. null: not held.
  const HOLDS = {
    '': 'half_automatic', 'full automatic needs a paid plan': 'needs_paid_plan', 'no submit button': 'no_submit_button',
    'needs input': 'needs_answer', 'limit reached': 'limit_reached', 'already applied': 'already_applied',
    'already tried': 'already_tried', 'blocked company': 'blocked_company', 'applied to this company recently': 'applied_recently',
    'below your minimum match': 'below_min_match', 'not an application form': 'not_application_form',
    [OPT_OUT]: 'employer_opt_out',
  };
  const holdCode = (why) => (why == null ? null : HOLDS[why] || String(why).toLowerCase().replace(/[^a-z]+/g, '_').slice(0, 40));

  // The frame holding the application form, from executeScript results
  // over every frame of a tab ({frameId, result: generic formHere()}).
  // A form that looks like an application wins, then the highest score;
  // null when no frame has a form.
  function pickFrame(results) {
    const rank = (r) => { const s = (r && r.result && r.result.score) || 0; return s && s + (r.result.application ? 1000 : 0); };
    let best = null;
    for (const r of results || []) if (rank(r) > 0 && (!best || rank(r) > rank(best))) best = r;
    return best;
  }

  // The word for a count: plural(1, 'field') is 'field', plural(3, 'field') 'fields'.
  const plural = (n, one, many = one + 's') => (n === 1 ? one : many);

  // The fillers and the run compare these reasons and log them, so they
  // stay as they are; the user reads them through reasonText().
  const REASONS = {
    'No application form on this page.': 'No application form found on this page.',
    'A CAPTCHA stands in front of the form. Solve it, then try again.': 'Complete the CAPTCHA, then try again.',
    'application form not found': "Couldn't find the application form.",
    'not on the page': "This field isn't on the page.",
    'job closed': 'This job is no longer accepting applications.',
    'job not found': "Couldn't find this job listing.",
    'page did not load': "The application page didn't load.",
    'submit button not found': "Couldn't find the Submit button. Submit the form yourself.",
    'no options to pick from': 'There are no options in this list.',
    'no dropdown on the page': "Couldn't find the dropdown for this question.",
    'no input to type into': "Couldn't find the field for this answer.",
    'no phone box on the page': "Couldn't find the phone number field.",
    'the phone country did not stick': "Couldn't set the phone country. Check it yourself.",
    'no file input': "Couldn't find the file upload field.",
    'needs a date': 'Enter the required date yourself.',
    'sections like this one are not filled': 'Fill in this section yourself.',
    'no CV saved in the extension': 'Add your resume in Settings, then try again.',
    captcha: 'This site asked you to complete a CAPTCHA.',
    'no confirmation after submitting': "The form was sent, but the site didn't confirm it. Check for a confirmation email.",
    'no confirmation': "The form was sent, but the site didn't confirm it. Check for a confirmation email.",
    'Greenhouse asked for an email security code': 'Greenhouse sent you a security code by email. Enter it on the page to continue.',
    'unsupported site': "This site isn't supported. Apply yourself.",
    'blocked company': 'This company is on your Never apply to list.',
    'applied to this company recently': 'You applied to this company recently.',
    'already applied': "You've already applied to this job.",
    'tab closed': 'The tab closed before the site confirmed the application.',
    'not submitted': 'The tab closed before the application was submitted.',
    'sign in first': 'This site needs you to sign in. Apply yourself.',
    'no Workday password': 'Add a Workday password in Settings.',
    'Workday account to verify': 'Click the link Workday emailed you to confirm your account, then try again.',
    'no email in the profile': 'Add your email under Auto apply settings.',
    'Workday sign-in form not found': "Couldn't find the Workday sign-in form.",
    'Workday account form not found': "Couldn't find the form to create a Workday account.",
    'ready to submit': 'Ready. Open the form and submit it yourself.',
    'unconfirmed: the form closed without a confirmation': "The form was sent, but the site didn't confirm it. Check for a confirmation email.",
    // Why Full automatic stopped after filling (autoSubmit).
    'full automatic needs a paid plan': 'Full automatic needs the Basic or Pro plan.',
    'no submit button': "Couldn't find the form's Submit button.",
    'needs input': "Some fields need your answer, so it wasn't submitted.",
    'limit reached': "You have no applications left on your plan, so it wasn't submitted.",
    'not an application form': "This page's form doesn't look like a job application, so it wasn't sent.",
    // api/attempts.py needs() knows a run's hold by this wording.
    [OPT_OUT]: 'This employer asks not to receive automated applications.',
  };
  const PREFIXES = [
    ['form errors: ', 'The form needs your attention: '],
    ['Ashby will not take this application: ', "Ashby couldn't submit this application: "],
    ['needs answer: ', 'Answer: '],
    ['Workday sign-in: ', "Couldn't sign in to Workday: "],
    ['Workday account: ', "Couldn't create a Workday account: "],
  ];

  // One reason's own wording, or null when it has none.
  function wording(r) {
    if (REASONS[r]) return REASONS[r];
    for (const [code, text] of PREFIXES) if (r.startsWith(code)) return text + r.slice(code.length);
    const opt = /^no option matches (".*")$/.exec(r);
    return opt ? `None of the options match ${opt[1]}.` : null;
  }

  // An internal reason as the popup, the card and the application history
  // show it. A field's own reason keeps its label ("Country: ..."), and a
  // reason with no wording of its own comes back unchanged.
  function reasonText(reason) {
    const r = String(reason == null ? '' : reason);
    const own = wording(r);
    if (own) return own;
    if (r.startsWith('could not fill ')) return "Couldn't fill in " + r.slice(15).split('; ').map(reasonText).join('; ');
    const field = /^(.+): ([^:]+)$/.exec(r);
    const text = field && wording(field[2]);
    return text ? `${field[1]}: ${text}` : r;
  }

  // What a fill did, for the popup and the card. Counts of zero are left out.
  function filledText(r) {
    const s = [`Filled ${r.filled} ${plural(r.filled, 'field')}.`];
    if (r.suggested) s.push(`AI suggested ${r.suggested} ${plural(r.suggested, 'answer')}. Check ${plural(r.suggested, 'the one', 'the ones')} outlined in amber.`);
    // A wizard's pages already passed (Workday): their outlines went with them.
    if (r.earlier) s.push(`AI answered ${r.earlier} ${plural(r.earlier, 'question on an earlier page', 'questions on earlier pages')}. Check ${plural(r.earlier, 'it', 'them')} on the review page.`);
    const missing = (r.missing || []).length, errors = (r.errors || []).length;
    if (missing) s.push(`${missing} ${plural(missing, 'needs', 'need')} your attention.`);
    if (errors) s.push(`Couldn't fill ${errors} ${plural(errors, 'field')}.`);
    return s.join(' ');
  }

  // What a Submit from the card or a Full automatic fill came to (background
  // submitHere, startSubmit), for the card and the popup.
  const SUBMITTED = 'Application submitted.';
  const UNCONFIRMED = "The site didn't confirm your application, so it counts as sent. If it wasn't, dispute it on your Auto apply page.";
  const quoted = (qs) => qs.map((q) => `"${q}"`).join(', ');
  const reviewText = (qs) => `Check the AI ${plural(qs.length, 'answer')} to ${quoted(qs)}, then submit the application.`;
  function sentText(s) {
    if (s && s.submitted) return SUBMITTED;
    if (s && s.unknown) return UNCONFIRMED;
    if (s && s.review) return reviewText(s.review);
    if (s && s.failed && /^captcha: human check/.test(s.failed)) {
      return "Not submitted. The site's human check stopped it. Use the site's Submit button.";
    }
    if (s && s.failed) return `Not submitted: ${reasonText(s.failed).replace(/\.$/, '')}.`;
    return reasonText((s && s.error) || 'Something went wrong. Reload the page and try again.');
  }

  // Sites that are never a job application, however often a page says
  // "apply": a GitHub folder named apply showed the card, and its Fill
  // button opened the folder.
  const NOT_JOBS = /(^|\.)(github\.com|gitlab\.com|bitbucket\.org|stackoverflow\.com|stackexchange\.com|npmjs\.com|pypi\.org|wikipedia\.org|reddit\.com|youtube\.com|news\.ycombinator\.com|dash\.cloudflare\.com|console\.aws\.amazon\.com|console\.cloud\.google\.com|vendors\.paddle\.com)$/i;
  const notJobSite = (host) => NOT_JOBS.test(String(host || ''));

  // Words that say a page is about a job (detect.js tests the URL, title
  // and heading). Only at the start of a word: "oceanofjobs" in a
  // dashboard's address is a name, not a posting.
  const JOBISH = /\b(?:job|career|apply|application|position|vacanc|opening|recruit|resume|cv\b|hiring|talent|bewerb|stelle|emploi|empleo)|משר|דרוש/i;
  const jobish = (text) => JOBISH.test(String(text || ''));

  const api = {
    notJobSite, jobish, pickFrame, normalise, classify, nationalNumber, profileValue, findAnswer, pickOption, fitsType, numberValue, planFill, isEeo, isStatement, mustAnswer, suggestable,
    appliedToday, isBlocked, screenJob, OPT_OUT, pickJobs, withQueued, budget, autoSubmit, holdCode, countryOf, plural, reasonText, filledText, sentText, SUBMITTED, UNCONFIRMED,
  };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.oojMatch = api;
})(globalThis);
