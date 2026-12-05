#pragma once

/* Connects to the FTP server and reads the greeting. Returns the reply
 * code (for example 220) when the server answers, or a negative error. */
int ftp_watch_probe(const char *ip, unsigned short port);

/* True when the probe connected but no greeting arrived before the
 * timeout: the symptom of a stuck accept loop. A refused or closed
 * connection is not, since the server closes connections it cannot serve
 * while memory is short during large transfers. */
int ftp_watch_probe_timed_out(int probe_result);

/* Appends the reason and the FTP thread report to the watch log. */
void ftp_watch_log(const char *reason, int probe_result);
