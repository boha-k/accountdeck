/* Times in words: window.AD.clock(), AD.hour(), AD.date(), AD.countdown(). Every clock time on the page comes from here, so
 * all of them follow this Mac's own choice between a 12-hour and a 24-hour clock.
 * Only that choice is asked of Intl. The words are written here: Intl's would be in the Mac's language, in the middle of
 * an English sentence. */
(() => {
  'use strict';
  const AD = window.AD = window.AD || {};

  const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DAY = 86400;
  const TWELVE_HOURS = new Intl.DateTimeFormat(undefined, { hour: 'numeric' }).resolvedOptions().hour12 === true;

  const two = (number) => String(number).padStart(2, '0');
  const dateOf = (at) => (typeof at === 'number' && Number.isFinite(at) ? new Date(at * 1000) : null);
  const now = () => (AD.app && AD.app.context ? AD.app.context.now : Date.now()) / 1000;

  function time(when) {
    const hour = when.getHours();
    const minute = two(when.getMinutes());
    return TWELVE_HOURS ? `${hour % 12 || 12}:${minute} ${hour < 12 ? 'AM' : 'PM'}` : `${two(hour)}:${minute}`;
  }

  /** A point in time (Unix seconds) as a clock time: "1:48 PM" or "13:48", and with its day when it is more than 24 hours
   * away: "Thu 9:00 AM". More than a week away it is the date alone, "Dec 24", because a weekday would name a nearer day. */
  AD.clock = (at) => {
    const when = dateOf(at);
    if (!when) return '–';
    const away = Math.abs(at - now());
    if (away <= DAY) return time(when);
    return away <= 7 * DAY ? `${DAYS[when.getDay()]} ${time(when)}` : AD.date(at);
  };

  /** A full hour of the day, 0 to 23: "10 PM" or "22:00". */
  AD.hour = (hour) => (TWELVE_HOURS ? `${hour % 12 || 12} ${hour < 12 ? 'AM' : 'PM'}` : `${two(hour)}:00`);

  /** The day of a point in time: "Dec 24", with the year when it isn't this one; with `weekday` "Tue Dec 24". */
  AD.date = (at, { weekday = false } = {}) => {
    const when = dateOf(at);
    if (!when) return '–';
    const year = when.getFullYear();
    return `${weekday ? `${DAYS[when.getDay()]} ` : ''}${MONTHS[when.getMonth()]} ${when.getDate()}${year === new Date(now() * 1000).getFullYear() ? '' : `, ${year}`}`;
  };

  /** A length of time, for "in {countdown}": "2d 4h", "1h 12m", "45m", and with seconds under 5 minutes, "4m 59s". The
   * server words its own the same way (rules.countdown_text). */
  AD.countdown = (seconds) => {
    if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '–';
    if (seconds <= 0) return 'now';
    if (seconds < 300) {
      const whole = Math.ceil(seconds);
      return whole < 60 ? `${whole}s` : `${Math.floor(whole / 60)}m ${two(whole % 60)}s`;
    }
    const minutes = Math.ceil(seconds / 60);
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    if (days) return hours ? `${days}d ${hours}h` : `${days}d`;
    if (hours) return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`;
    return `${minutes}m`;
  };
})();
