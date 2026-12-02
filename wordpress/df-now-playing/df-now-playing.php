<?php
/**
 * Plugin Name:       DF Now Playing
 * Description:       Mostra in tempo reale cosa suona la radio dell'ufficio (Radio Remote di Digital Faber). Shortcode: [df_now_playing]
 * Version:           1.1.0
 * Requires at least: 5.8
 * Requires PHP:      7.4
 * Author:            Digital Faber
 * Author URI:        https://digitalfaber.it
 * License:           GPL-2.0-or-later
 * Text Domain:       df-now-playing
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'DFNP_VERSION', '1.1.0' );
define( 'DFNP_URL', plugin_dir_url( __FILE__ ) );

/* ------------------------------------------------------------------ opzioni */

function dfnp_defaults() {
	return array(
		'stale_min'    => 15,
		'label'        => 'In onda ora in ufficio',
		'paused_text'  => 'Radio in pausa',
		'offline_text' => 'Radio spenta: ci sentiamo in orario di ufficio',
	);
}

function dfnp_settings() {
	return wp_parse_args( (array) get_option( 'dfnp_settings', array() ), dfnp_defaults() );
}

function dfnp_new_token() {
	return wp_generate_password( 40, false, false );
}

register_activation_hook( __FILE__, function () {
	if ( ! get_option( 'dfnp_token' ) ) {
		add_option( 'dfnp_token', dfnp_new_token(), '', false );
	}
} );

/* ------------------------------------------------------------------ stato */

/** Stato pubblico: solo dati di presentazione, con controllo di freschezza. */
function dfnp_public_state() {
	$s     = dfnp_settings();
	$state = get_option( 'dfnp_state', array() );
	$ts    = isset( $state['ts'] ) ? (int) $state['ts'] : 0;
	$age   = $ts ? time() - $ts : null;
	$out   = array(
		'on_air'  => false,
		'reason'  => 'offline',
		'station' => '',
		'title'   => '',
		'source'  => '',
		'logo'    => '',
		'link'    => '',
		'age'     => $age,
	);
	if ( ! $ts || $age > (int) $s['stale_min'] * 60 ) {
		return $out;                                   // nessun aggiornamento recente: fuori onda
	}
	if ( empty( $state['on_air'] ) ) {
		$out['reason'] = ( isset( $state['reason'] ) && 'paused' === $state['reason'] ) ? 'paused' : 'offline';
		return $out;
	}
	foreach ( array( 'station', 'title', 'source', 'logo', 'link' ) as $k ) {
		$out[ $k ] = isset( $state[ $k ] ) ? $state[ $k ] : '';
	}
	$out['on_air'] = true;
	$out['reason'] = '';
	return $out;
}

/* ------------------------------------------------------------------ REST */

add_action( 'rest_api_init', function () {
	register_rest_route( 'dfnp/v1', '/update', array(
		'methods'             => 'POST',
		'callback'            => 'dfnp_rest_update',
		'permission_callback' => 'dfnp_rest_auth',
	) );
	register_rest_route( 'dfnp/v1', '/now', array(
		'methods'             => 'GET',
		'callback'            => 'dfnp_rest_now',
		'permission_callback' => '__return_true',
	) );
} );

function dfnp_rest_auth( WP_REST_Request $req ) {
	$token = (string) get_option( 'dfnp_token', '' );
	$sent  = (string) $req->get_header( 'x-dfnp-token' );
	if ( '' === $token || '' === $sent || ! hash_equals( $token, $sent ) ) {
		return new WP_Error( 'dfnp_forbidden', 'Token non valido', array( 'status' => 403 ) );
	}
	return true;
}

function dfnp_clean_url( $url ) {
	$url = esc_url_raw( (string) $url, array( 'http', 'https' ) );
	return $url ? mb_substr( $url, 0, 500 ) : '';
}

function dfnp_rest_update( WP_REST_Request $req ) {
	$p      = (array) $req->get_json_params();
	$reason = isset( $p['reason'] ) ? sanitize_key( $p['reason'] ) : '';
	$state  = array(
		'on_air'  => ! empty( $p['on_air'] ),
		'reason'  => in_array( $reason, array( 'paused', 'off_hours' ), true ) ? $reason : '',
		'station' => mb_substr( sanitize_text_field( isset( $p['station'] ) ? $p['station'] : '' ), 0, 120 ),
		'title'   => mb_substr( sanitize_text_field( isset( $p['title'] ) ? $p['title'] : '' ), 0, 200 ),
		'source'  => mb_substr( sanitize_text_field( isset( $p['source'] ) ? $p['source'] : '' ), 0, 40 ),
		'logo'    => dfnp_clean_url( isset( $p['logo'] ) ? $p['logo'] : '' ),
		'link'    => dfnp_clean_url( isset( $p['link'] ) ? $p['link'] : '' ),
		'ts'      => time(),
	);
	update_option( 'dfnp_state', $state, false );
	return rest_ensure_response( array( 'ok' => true ) );
}

function dfnp_rest_now() {
	$res = rest_ensure_response( dfnp_public_state() );
	$res->header( 'Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0' );
	return $res;
}

/* ------------------------------------------------------------------ shortcode */

add_shortcode( 'df_now_playing', 'dfnp_shortcode' );

function dfnp_shortcode() {
	$s  = dfnp_settings();
	$st = dfnp_public_state();
	wp_enqueue_style( 'dfnp', DFNP_URL . 'assets/widget.css', array(), DFNP_VERSION );
	wp_enqueue_script( 'dfnp', DFNP_URL . 'assets/widget.js', array(), DFNP_VERSION, true );

	$cfg = array(
		'endpoint' => esc_url_raw( rest_url( 'dfnp/v1/now' ) ),
		'paused'   => $s['paused_text'],
		'offline'  => $s['offline_text'],
	);
	ob_start();
	?>
	<div class="dfnp <?php echo $st['on_air'] ? 'is-live' : 'is-off'; ?>" data-dfnp="<?php echo esc_attr( wp_json_encode( $cfg ) ); ?>" aria-live="polite">
		<div class="dfnp-head">
			<span class="dfnp-dot" aria-hidden="true"></span>
			<span class="dfnp-label"><?php echo esc_html( $s['label'] ); ?></span>
		</div>
		<div class="dfnp-body">
			<div class="dfnp-cover">
				<img class="dfnp-logo" alt="" src="<?php echo esc_url( $st['logo'] ); ?>" <?php echo $st['logo'] ? '' : 'hidden'; ?> referrerpolicy="no-referrer" loading="lazy" onerror="this.hidden=true">
				<svg class="dfnp-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4.9 19.1a10 10 0 0 1 0-14.2M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4M19.1 4.9a10 10 0 0 1 0 14.2"/><circle cx="12" cy="12" r="2"/></svg>
			</div>
			<div class="dfnp-info">
				<strong class="dfnp-station"><?php
					if ( $st['on_air'] && $st['link'] ) {
						echo '<a href="' . esc_url( $st['link'] ) . '" target="_blank" rel="noopener noreferrer nofollow">' . esc_html( $st['station'] ) . '</a>';
					} else {
						echo esc_html( $st['on_air'] ? $st['station'] : ( 'paused' === $st['reason'] ? $s['paused_text'] : $s['offline_text'] ) );
					}
				?></strong>
				<span class="dfnp-title"><?php echo esc_html( $st['on_air'] ? $st['title'] : '' ); ?></span>
				<span class="dfnp-meta"><?php echo esc_html( $st['on_air'] ? $st['source'] : '' ); ?></span>
			</div>
			<div class="dfnp-eq" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div>
		</div>
	</div>
	<?php
	return ob_get_clean();
}

/* ------------------------------------------------------------------ impostazioni */

add_action( 'admin_menu', function () {
	add_options_page( 'DF Now Playing', 'DF Now Playing', 'manage_options', 'df-now-playing', 'dfnp_admin_page' );
} );

add_action( 'admin_init', function () {
	register_setting( 'dfnp', 'dfnp_settings', array(
		'type'              => 'array',
		'sanitize_callback' => function ( $in ) {
			$d = dfnp_defaults();
			return array(
				'stale_min'    => max( 2, min( 240, (int) ( isset( $in['stale_min'] ) ? $in['stale_min'] : $d['stale_min'] ) ) ),
				'label'        => sanitize_text_field( isset( $in['label'] ) ? $in['label'] : $d['label'] ),
				'paused_text'  => sanitize_text_field( isset( $in['paused_text'] ) ? $in['paused_text'] : $d['paused_text'] ),
				'offline_text' => sanitize_text_field( isset( $in['offline_text'] ) ? $in['offline_text'] : $d['offline_text'] ),
			);
		},
	) );
	if ( isset( $_POST['dfnp_regen'] ) && current_user_can( 'manage_options' ) && check_admin_referer( 'dfnp_regen' ) ) {
		update_option( 'dfnp_token', dfnp_new_token(), false );
		add_settings_error( 'dfnp', 'regen', 'Nuovo token generato: aggiornalo in Radio Remote.', 'updated' );
	}
} );

function dfnp_admin_page() {
	if ( ! current_user_can( 'manage_options' ) ) {
		return;
	}
	if ( ! get_option( 'dfnp_token' ) ) {
		update_option( 'dfnp_token', dfnp_new_token(), false );
	}
	$s     = dfnp_settings();
	$st    = dfnp_public_state();
	$token = get_option( 'dfnp_token' );
	settings_errors( 'dfnp' );
	?>
	<div class="wrap">
		<h1>DF Now Playing</h1>
		<p>Riceve da Radio Remote cosa suona la radio dell'ufficio e lo mostra con lo shortcode <code>[df_now_playing]</code>.</p>

		<h2>Collegamento con Radio Remote</h2>
		<table class="form-table" role="presentation">
			<tr><th>Indirizzo del sito</th><td><code><?php echo esc_html( home_url() ); ?></code><p class="description">Da inserire in Radio Remote → Impostazioni → Sito web.</p></td></tr>
			<tr><th>Token</th><td>
				<input type="text" class="regular-text code" readonly value="<?php echo esc_attr( $token ); ?>" onclick="this.select()">
				<p class="description">Copialo in Radio Remote. Chi lo conosce può aggiornare il widget: non pubblicarlo.</p>
				<form method="post" style="margin-top:8px"><?php wp_nonce_field( 'dfnp_regen' ); ?>
					<button class="button" name="dfnp_regen" value="1" onclick="return confirm('Generare un nuovo token? Quello attuale smetterà di funzionare.')">Rigenera token</button>
				</form>
			</td></tr>
			<tr><th>Ultimo aggiornamento</th><td>
				<?php if ( null === $st['age'] ) : ?>
					Nessuno ancora.
				<?php else : ?>
					<?php echo esc_html( human_time_diff( time() - $st['age'] ) ); ?> fa —
					<?php echo $st['on_air'] ? esc_html( $st['station'] . ( $st['title'] ? ' · ' . $st['title'] : '' ) ) : 'fuori onda'; ?>
				<?php endif; ?>
			</td></tr>
			<tr><th>Endpoint pubblico</th><td><code><?php echo esc_html( rest_url( 'dfnp/v1/now' ) ); ?></code></td></tr>
		</table>

		<h2>Testi e comportamento</h2>
		<form method="post" action="options.php">
			<?php settings_fields( 'dfnp' ); ?>
			<table class="form-table" role="presentation">
				<tr><th><label for="dfnp-label">Etichetta</label></th><td><input id="dfnp-label" class="regular-text" name="dfnp_settings[label]" value="<?php echo esc_attr( $s['label'] ); ?>"></td></tr>
				<tr><th><label for="dfnp-paused">Testo in pausa</label></th><td><input id="dfnp-paused" class="regular-text" name="dfnp_settings[paused_text]" value="<?php echo esc_attr( $s['paused_text'] ); ?>"></td></tr>
				<tr><th><label for="dfnp-off">Testo fuori orario</label></th><td><input id="dfnp-off" class="regular-text" name="dfnp_settings[offline_text]" value="<?php echo esc_attr( $s['offline_text'] ); ?>"></td></tr>
				<tr><th><label for="dfnp-stale">Fuori onda dopo</label></th><td><input id="dfnp-stale" type="number" min="2" max="240" name="dfnp_settings[stale_min]" value="<?php echo esc_attr( $s['stale_min'] ); ?>"> minuti senza aggiornamenti</td></tr>
			</table>
			<?php submit_button(); ?>
		</form>

		<h2>Anteprima</h2>
		<div style="max-width:480px"><?php echo dfnp_shortcode(); // phpcs:ignore WordPress.Security.EscapeOutput ?></div>
	</div>
	<?php
}

register_uninstall_hook( __FILE__, 'dfnp_uninstall' );
function dfnp_uninstall() {
	delete_option( 'dfnp_token' );
	delete_option( 'dfnp_state' );
	delete_option( 'dfnp_settings' );
}
