// A read that failed where its result should be. Said in place, with a way to
// try again, so an empty list never stands in for "could not load".
export default function LoadError({ what, onRetry }) {
  return (
    <div className="load-error" role="alert">
      <span>Could not load {what}.</span>
      {onRetry && (
        <button type="button" className="load-error-retry" onClick={onRetry}>Retry</button>
      )}
    </div>
  )
}
