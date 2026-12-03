<?php
/**
 * Nova Graphics mail relay (Code Snippets, "Run snippet everywhere").
 *
 * Lets graphics.novastraining.com send notification emails through this WordPress site's
 * normal mail (the same way Fluent Forms contact forms are delivered).
 *
 * POST /wp-json/nova/v1/pair    {"key": "..."}   One-time: stores a hash of the graphics server's key.
 *                                                Only works once, and only within 3 days of this snippet first running.
 * GET  /wp-json/nova/v1/status                   {"paired": true|false}
 * POST /wp-json/nova/v1/notify  header X-Nova-Key, {"subject","body","reply_to"}
 *                                                Emails info@novastraining.com. Max 60 per hour.
 * To re-pair, delete the "nova_notify_keyhash" option (or deactivate and reactivate this snippet).
 */
add_action( 'rest_api_init', function () {
	if ( ! get_option( 'nova_notify_installed' ) ) {
		update_option( 'nova_notify_installed', time(), false );
	}
	$ns = 'nova/v1';

	register_rest_route( $ns, '/status', array(
		'methods'             => 'GET',
		'permission_callback' => '__return_true',
		'callback'            => function () {
			return array( 'paired' => (bool) get_option( 'nova_notify_keyhash' ) );
		},
	) );

	register_rest_route( $ns, '/pair', array(
		'methods'             => 'POST',
		'permission_callback' => '__return_true',
		'callback'            => function ( WP_REST_Request $r ) {
			if ( get_option( 'nova_notify_keyhash' ) ) {
				return new WP_Error( 'already_paired', 'Already paired.', array( 'status' => 409 ) );
			}
			if ( time() - (int) get_option( 'nova_notify_installed' ) > 3 * DAY_IN_SECONDS ) {
				return new WP_Error( 'pairing_closed', 'Pairing window closed.', array( 'status' => 403 ) );
			}
			$key = (string) $r->get_param( 'key' );
			if ( strlen( $key ) < 40 ) {
				return new WP_Error( 'bad_key', 'Key too short.', array( 'status' => 400 ) );
			}
			update_option( 'nova_notify_keyhash', hash( 'sha256', $key ), false );
			return array( 'paired' => true );
		},
	) );

	register_rest_route( $ns, '/notify', array(
		'methods'             => 'POST',
		'permission_callback' => function ( WP_REST_Request $r ) {
			$hash = get_option( 'nova_notify_keyhash' );
			$key  = (string) $r->get_header( 'x-nova-key' );
			return $hash && $key && hash_equals( $hash, hash( 'sha256', $key ) );
		},
		'callback'            => function ( WP_REST_Request $r ) {
			$n = (int) get_transient( 'nova_notify_count' );
			if ( $n >= 60 ) {
				return new WP_Error( 'rate_limited', 'Too many messages this hour.', array( 'status' => 429 ) );
			}
			set_transient( 'nova_notify_count', $n + 1, HOUR_IN_SECONDS );
			$subject = mb_substr( sanitize_text_field( (string) $r->get_param( 'subject' ) ), 0, 200 );
			$body    = mb_substr( wp_strip_all_tags( (string) $r->get_param( 'body' ) ), 0, 8000 );
			$reply   = sanitize_email( (string) $r->get_param( 'reply_to' ) );
			$headers = array( 'Content-Type: text/plain; charset=UTF-8' );
			if ( $reply && is_email( $reply ) ) {
				$headers[] = 'Reply-To: ' . $reply;
			}
			$ok = wp_mail( 'info@novastraining.com', $subject ? $subject : 'Message from Nova Graphics', $body, $headers );
			return array( 'sent' => (bool) $ok );
		},
	) );
} );
