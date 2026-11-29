import { useEffect, useMemo, useState } from 'react';
import './student-portal.css';
import { apiRequest } from './api';
import { suppliedClassVideos } from './class-videos';

function formatBookingTime(value) {
  if (!value) return 'Flexible schedule';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString('en-IN', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function StudentPortal() {
  const [programs, setPrograms] = useState([]);
  const [cohorts, setCohorts] = useState([]);
  const [videos, setVideos] = useState(suppliedClassVideos);
  const [enrolledPrograms, setEnrolledPrograms] = useState([]);
  const [bookings, setBookings] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [email] = useState(() => window.localStorage.getItem('adyant_member_email') || window.localStorage.getItem('adyant_student_email') || '');
  const [displayName, setDisplayName] = useState(() => window.localStorage.getItem('adyant_member_name') || '');
  const [activeTab, setActiveTab] = useState('Overview');

  useEffect(() => {
    const token = window.localStorage.getItem('adyant_member_token') || '';
    const dashboardRequest = token
      ? apiRequest('/student/dashboard', { headers: { Authorization: `Bearer ${token}` } }).catch(() => null)
      : Promise.resolve(null);

    Promise.all([apiRequest('/programs'), apiRequest('/videos'), dashboardRequest])
      .then(([catalog, library, dashboard]) => {
        setPrograms(catalog.programs || []);
        setCohorts(catalog.cohorts || []);
        setVideos([...suppliedClassVideos, ...(library.videos || [])]);
        if (dashboard) {
          setEnrolledPrograms(dashboard.enrolled_programs || []);
          setBookings(dashboard.bookings || []);
          if (dashboard.name) {
            setDisplayName(dashboard.name);
            window.localStorage.setItem('adyant_member_name', dashboard.name);
          }
        }
      })
      .catch((requestError) => setError(requestError.message))
      .finally(() => setLoading(false));
  }, []);

  const initials = useMemo(() => (displayName || email.split('@')[0] || 'Student').slice(0, 2).toUpperCase(), [displayName, email]);
  const paidBookings = useMemo(
    () => bookings.filter((item) => ['paid', 'confirmed', 'active'].includes(String(item.status || '').toLowerCase())),
    [bookings],
  );
  const enrolledIds = useMemo(() => new Set(enrolledPrograms.map((item) => item.id)), [enrolledPrograms]);
  const explorePrograms = useMemo(
    () => programs.filter((program) => !enrolledIds.has(program.id)),
    [programs, enrolledIds],
  );

  return <div className="student-shell">
    <aside className="student-sidebar">
      <a className="student-brand" href="/home"><span className="student-brand-mark">A</span><span>Adyant Associates<small>STUDENT PORTAL</small></span></a>
      <div className="student-side-label">LEARNING SPACE</div>
      <nav className="student-side-nav" aria-label="Student portal sections">
        {['Overview', 'My programs', 'Learning library', 'Bookings', 'Certificates'].map((tab, index) => <button key={tab} className={activeTab === tab ? 'active' : ''} onClick={() => { setActiveTab(tab); document.getElementById(`student-${index}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' }); }} type="button"><span aria-hidden="true">{['⌂', '▤', '▶', '◷', '✧'][index]}</span>{tab}{tab === 'My programs' && <b>{enrolledPrograms.length}</b>}{tab === 'Bookings' && paidBookings.length > 0 && <b>{paidBookings.length}</b>}</button>)}
      </nav>
      <div className="student-sidebar-bottom"><span className="student-help-icon">?</span><div><strong>Need a hand?</strong><small>Our team is here to help.</small></div><a href="/support" aria-label="Contact support">→</a></div>
    </aside>

    <main className="student-main">
      <header className="student-topbar"><div className="student-breadcrumb">Student Portal <span>/</span> <b>{activeTab}</b></div><div className="student-top-actions"><a className="student-avatar" href="/student-profile" title={email || 'Student profile'} aria-label="Open your profile">{initials}</a></div></header>
      <div className="student-content">
        <section className="student-welcome" id="student-0"><div><span className="student-kicker">YOUR LEARNING SPACE</span><h1>Welcome{displayName ? `, ${displayName}` : email ? `, ${email.split('@')[0]}` : ''} <span>✦</span></h1><p>Your programs, learning materials, and next steps—all in one place.</p></div></section>

        {error && <div className="student-notice" role="alert"><strong>Some portal information could not load.</strong> {error} <button type="button" onClick={() => window.location.reload()}>Try again</button></div>}

        <section className="student-summary-grid" aria-label="Learning summary">
          <article><span className="student-summary-icon blue">▤</span><div><small>ACTIVE PROGRAMS</small><strong>{enrolledPrograms.length}</strong><em>{enrolledPrograms.length ? 'Enrolled & ready to access' : 'No active enrollments yet'}</em></div></article>
          <article><span className="student-summary-icon green">◉</span><div><small>LEARNING PROGRESS</small><strong>{enrolledPrograms.length ? 'Active' : '—'}</strong><em>{enrolledPrograms.length ? 'Access unlocked' : 'Progress appears after enrollment'}</em></div></article>
          <article><span className="student-summary-icon amber">◷</span><div><small>UPCOMING SESSIONS</small><strong>{paidBookings.length || '—'}</strong><em>{paidBookings.length ? formatBookingTime(paidBookings[0].preferred_time) : 'No booking details on file'}</em></div></article>
          <article><span className="student-summary-icon violet">✧</span><div><small>CERTIFICATES</small><strong>0</strong><em>Earned after program completion</em></div></article>
        </section>

        <section className="student-section" id="student-1"><div className="student-section-heading"><div><span className="student-kicker">YOUR JOURNEY</span><h2>My programs</h2></div><a href="/membership">Browse all programs <span>→</span></a></div>
          {enrolledPrograms.length ? <div className="student-program-grid">{enrolledPrograms.map((program) => <ProgramCard key={program.id} program={program} cohort={cohorts.find((item) => item.program_id === program.id)} enrolled />)}</div> : <div className="student-empty"><div className="student-empty-symbol">▤</div><div><h3>Your learning journey starts here</h3><p>There are no active enrollments linked to this browse session. Explore our programs to find the right next step.</p><a href="/membership">Explore programs <span>→</span></a></div></div>}
        </section>

        <section className="student-section student-catalog-section"><div className="student-section-heading"><div><span className="student-kicker">FIND YOUR NEXT STEP</span><h2>Programs to explore</h2></div><a href="/membership">Explore programs <span>→</span></a></div>
          {loading ? <p className="student-loading">Loading programs…</p> : <div className="student-program-grid">{explorePrograms.map((program) => <ProgramCard key={program.id} program={program} cohort={cohorts.find((item) => item.program_id === program.id)} />)}</div>}
        </section>

        <section className="student-section" id="student-2"><div className="student-section-heading"><div><span className="student-kicker">WATCH &amp; LEARN</span><h2>Learning library</h2></div></div>
          {loading ? <p className="student-loading">Loading learning materials…</p> : <div className="student-library-grid"><article className="student-feature-video"><div className="student-feature-art"><div className="student-art-orbit orbit-one"/><div className="student-art-orbit orbit-two"/><span>AA</span></div><div className="student-feature-copy"><span>PREVIOUS CLASSES</span><h3>Class recordings</h3><a href="/student-classroom">View classroom preview →</a></div></article>
            <div className="student-material-list"><div className="student-material-head"><strong>Previous classes</strong><span>{videos.length} {videos.length === 1 ? 'class' : 'classes'}</span></div>{videos.slice(0, 2).map((video) => <div className="student-material-row" key={video.id}><span className="material-play">▶</span><span><strong>{video.title}</strong><small>{video.date || video.created_date || 'Class recording'}</small></span></div>)}</div>
          </div>}
        </section>

        <section className="student-lower-grid">
          <article className="student-detail-card" id="student-3">
            <div className="student-section-heading compact"><div><span className="student-kicker">LIVE &amp; UPCOMING</span><h2>Bookings</h2></div><span className="student-card-icon">◷</span></div>
            {bookings.length ? (
              <div className="student-booking-list">
                {bookings.map((item) => {
                  const isPaid = ['paid', 'confirmed', 'active'].includes(String(item.status || '').toLowerCase());
                  const matchedProgram = programs.find((p) => p.id === (item.plan_id || 'ready-mock-preparation'));
                  return (
                    <div className={`student-booking-row ${isPaid ? 'paid' : 'pending'}`} key={item.id}>
                      <div>
                        <strong>{matchedProgram?.title || 'Mock Interview Session'}</strong>
                        <small>Session: {formatBookingTime(item.preferred_time)}</small>
                        {item.razorpay_payment_id && <small>Payment ID: {item.razorpay_payment_id}</small>}
                      </div>
                      <div className="student-booking-right">
                        <span className={`student-booking-badge ${isPaid ? 'paid' : 'pending'}`}>
                          {isPaid ? '✓ PAID' : 'PENDING'}
                        </span>
                        {item.amount_inr ? <small>₹{Number(item.amount_inr).toLocaleString('en-IN')}</small> : null}
                      </div>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="student-detail-empty"><div>◷</div><h3>No upcoming sessions</h3><p>Confirmed mock interview and cohort booking details will appear here.</p><a href="/mock-interview">Explore mock interview practice →</a></div>
            )}
          </article>
          <article className="student-detail-card" id="student-4"><div className="student-section-heading compact"><div><span className="student-kicker">YOUR ACHIEVEMENTS</span><h2>Certificates</h2></div><span className="student-card-icon violet">✧</span></div><div className="student-certificate-empty"><div className="certificate-shape">✧</div><h3>Your achievements will live here</h3><p>Complete an enrolled program to earn and access certificates.</p><span className="certificate-status">0 CERTIFICATES EARNED</span></div></article>
        </section>
        <footer className="student-footer"><span>© 2026 Adyant Associates</span><div><a href="/support">Help &amp; support</a><a href="/privacy">Privacy</a></div></footer>
      </div>
    </main>
  </div>;
}

function ProgramCard({ program, cohort, enrolled = false }) {
  const actionHref = enrolled
    ? (program.id === 'ready-mock-preparation' ? '/mock-interview' : '/student-classroom')
    : `/checkout?plan=${encodeURIComponent(program.id)}`;
  return <article className={`student-program-card ${enrolled ? 'enrolled' : ''}`}>
    <div className="student-program-art"><span>AA</span><small>{program.type || 'LEARNING PROGRAM'}</small></div>
    <div className="student-program-body">
      <div className="student-program-status">
        <span className={enrolled ? 'catalog-enrolled' : 'catalog-available'}>
          {enrolled ? '✓ ENROLLED · PAID' : program.status === 'coming_soon' ? 'COMING SOON' : 'AVAILABLE'}
        </span>
        <small>{program.format}</small>
      </div>
      <h3>{program.title}</h3>
      <p>{program.description || 'Explore the details and learning outcomes for this program.'}</p>
      <div className="student-program-meta">
        <span>{enrolled ? `Paid ${program.paid_date || ''}` : cohort ? `Next start ${cohort.start_date}` : 'Flexible access'}</span>
        <a className="student-program-action" href={actionHref}>{enrolled ? 'Open program →' : 'Enroll now →'}</a>
      </div>
    </div>
  </article>;
}

export default StudentPortal;
