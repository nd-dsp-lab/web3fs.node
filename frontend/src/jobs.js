// Polling may check an existing transaction, but must never sign or resend one.
export async function refreshJobs(api, active = () => true) {
  const jobs = await api('/jobs');
  if (!active()) return jobs;
  const pending = jobs.find(job => job.state === 'confirming');
  if (!pending) return jobs;
  try {
    await api(`/jobs/${pending.id}/confirm`, 'POST');
  } catch (error) {
    // Another tab or a manual check may already have advanced this job.
    if (error.status !== 409) throw error;
  }
  if (!active()) return jobs;
  return api('/jobs');
}
