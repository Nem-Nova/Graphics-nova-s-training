<?php
/**
 * Nova Graphics mail relay (Code Snippets, "Run snippet everywhere").
 *
 * Every 5 minutes, picks up emails that graphics.novastraining.com has queued (customer proof and
 * download links, pack codes, and requests for info@novastraining.com) and sends them from
 * info@novastraining.com with this site's normal WordPress mail (the same way contact forms arrive).
 * WordPress.com blocks requests coming from servers, so this site fetches instead of being called.
 *
 * On first run it makes a random key and registers it with the graphics server (one time only).
 * GET /wp-json/nova/v1/status shows {"paired": true|false, "last_check": ...}.
 * To re-pair: delete the graphics server's wp_relay.keyhash file and the "nova_relay_key" option.
 */
if ( ! defined( 'NOVA_RELAY_BASE' ) ) {
	define( 'NOVA_RELAY_BASE', 'https://graphics.novastraining.com/relay' );
}

add_filter( 'cron_schedules', function ( $s ) {
	$s['nova_five_minutes'] = array( 'interval' => 300, 'display' => 'Every 5 minutes (Nova relay)' );
	return $s;
} );

add_action( 'init', function () {
	if ( ! wp_next_scheduled( 'nova_relay_poll' ) ) {
		wp_schedule_event( time() + 60, 'nova_five_minutes', 'nova_relay_poll' );
	}
} );

if ( ! function_exists( 'nova_relay_pair' ) ) :
function nova_relay_pair() {
	if ( get_option( 'nova_relay_key' ) ) {
		return true;
	}
	$key = wp_generate_password( 64, false, false );
	$r   = wp_remote_post( NOVA_RELAY_BASE . '/pair', array(
		'timeout' => 20,
		'headers' => array( 'Content-Type' => 'application/json' ),
		'body'    => wp_json_encode( array( 'key' => $key ) ),
	) );
	if ( ! is_wp_error( $r ) && 200 === wp_remote_retrieve_response_code( $r ) ) {
		update_option( 'nova_relay_key', $key, false );
		return true;
	}
	update_option( 'nova_relay_last_error', is_wp_error( $r ) ? $r->get_error_message() : 'pair ' . wp_remote_retrieve_response_code( $r ), false );
	return false;
}
endif;

add_action( 'nova_relay_poll', function () {
	if ( ! nova_relay_pair() ) {
		return;
	}
	$hdr = array( 'X-Nova-Key' => get_option( 'nova_relay_key' ), 'Content-Type' => 'application/json' );
	$r   = wp_remote_get( NOVA_RELAY_BASE . '/outbox', array( 'timeout' => 20, 'headers' => $hdr ) );
	update_option( 'nova_relay_last_check', time(), false );
	if ( is_wp_error( $r ) || 200 !== wp_remote_retrieve_response_code( $r ) ) {
		update_option( 'nova_relay_last_error', is_wp_error( $r ) ? $r->get_error_message() : 'outbox ' . wp_remote_retrieve_response_code( $r ), false );
		return;
	}
	$data = json_decode( wp_remote_retrieve_body( $r ), true );
	$done = array();
	foreach ( (array) ( $data['messages'] ?? array() ) as $m ) {
		$to      = sanitize_email( (string) ( $m['to'] ?? '' ) );
		$to      = ( $to && is_email( $to ) ) ? $to : 'info@novastraining.com';
		$headers = array( 'Content-Type: text/plain; charset=UTF-8', "From: Nova's Training <info@novastraining.com>" );
		$reply   = sanitize_email( (string) ( $m['reply_to'] ?? '' ) );
		if ( $reply && is_email( $reply ) ) {
			$headers[] = 'Reply-To: ' . $reply;
		} elseif ( 'info@novastraining.com' !== $to ) {
			$headers[] = 'Reply-To: info@novastraining.com';
		}
		$subject = mb_substr( sanitize_text_field( (string) ( $m['subject'] ?? '' ) ), 0, 200 );
		$body    = mb_substr( wp_strip_all_tags( (string) ( $m['body'] ?? '' ) ), 0, 8000 );
		$html    = (string) ( $m['html'] ?? '' );
		$alt     = null;
		if ( '' !== $html ) {
			// HTML version with the logo; the plain text goes along as the alternative part.
			$headers[0] = 'Content-Type: text/html; charset=UTF-8';
			$plain      = $body;
			$alt        = function ( $phpmailer ) use ( $plain ) { $phpmailer->AltBody = $plain; };
			add_action( 'phpmailer_init', $alt );
			$body = mb_substr( wp_kses( $html, array(
				'html' => array( 'lang' => true ), 'head' => array(), 'meta' => array( 'charset' => true ),
				'title' => array(), 'body' => array( 'style' => true ), 'div' => array( 'style' => true ),
				'p' => array( 'style' => true ), 'br' => array(), 'a' => array( 'href' => true, 'style' => true ),
				'img' => array( 'src' => true, 'alt' => true, 'width' => true, 'style' => true ),
			) ), 0, 40000 );
		}
		$ok = wp_mail( $to, $subject ? $subject : "Message from Nova's Training", $body, $headers );
		if ( $alt ) {
			remove_action( 'phpmailer_init', $alt );
		}
		if ( $ok ) {
			$done[] = (int) $m['id'];
		}
	}
	if ( $done ) {
		wp_remote_post( NOVA_RELAY_BASE . '/ack', array(
			'timeout' => 20,
			'headers' => $hdr,
			'body'    => wp_json_encode( array( 'ids' => $done ) ),
		) );
	}
	delete_option( 'nova_relay_last_error' );
} );

add_action( 'rest_api_init', function () {
	register_rest_route( 'nova/v1', '/status', array(
		'methods'             => 'GET',
		'permission_callback' => '__return_true',
		'callback'            => function () {
			return array(
				'paired'     => (bool) get_option( 'nova_relay_key' ),
				'last_check' => (int) get_option( 'nova_relay_last_check' ),
				'error'      => (string) get_option( 'nova_relay_last_error' ),
			);
		},
	) );
} );
