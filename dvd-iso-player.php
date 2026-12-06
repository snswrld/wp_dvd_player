<?php
/**
 * Plugin Name: DVD ISO Player
 * Description: Plays a DVD ISO (menus included) streamed from your own playback server. Use [dvd_player src="https://..."].
 * Version:     0.1.0
 * Requires PHP: 7.4
 * License:     GPL-2.0-or-later
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

final class DVDISO_Player {

	const OPT = 'dvdiso_settings';
	const VER = '0.1.0';

	private static $localized = false;

	public static function init() {
		add_action( 'admin_menu', [ __CLASS__, 'admin_menu' ] );
		add_action( 'admin_init', [ __CLASS__, 'register_settings' ] );
		add_action( 'rest_api_init', [ __CLASS__, 'register_routes' ] );
		add_action( 'wp_enqueue_scripts', [ __CLASS__, 'register_assets' ] );
		add_shortcode( 'dvd_player', [ __CLASS__, 'shortcode' ] );
	}

	/* ---------- Settings ---------- */

	public static function opts() {
		return wp_parse_args(
			get_option( self::OPT, [] ),
			[
				'service_url'   => '',
				'secret'        => '',
				'require_login' => 0,
				'token_ttl'     => 120,
			]
		);
	}

	public static function admin_menu() {
		add_options_page( 'DVD ISO Player', 'DVD ISO Player', 'manage_options', 'dvdiso', [ __CLASS__, 'settings_page' ] );
	}

	public static function register_settings() {
		register_setting(
			'dvdiso',
			self::OPT,
			[
				'sanitize_callback' => function ( $in ) {
					return [
						'service_url'   => untrailingslashit( esc_url_raw( $in['service_url'] ?? '', [ 'https' ] ) ),
						'secret'        => sanitize_text_field( $in['secret'] ?? '' ),
						'require_login' => empty( $in['require_login'] ) ? 0 : 1,
						'token_ttl'     => max( 30, min( 600, (int) ( $in['token_ttl'] ?? 120 ) ) ),
					];
				},
			]
		);
	}

	public static function settings_page() {
		$o = self::opts();
		?>
		<div class="wrap">
			<h1>DVD ISO Player</h1>
			<form method="post" action="options.php">
				<?php settings_fields( 'dvdiso' ); ?>
				<table class="form-table" role="presentation">
					<tr>
						<th><label for="dvdiso_url">Playback service URL</label></th>
						<td><input id="dvdiso_url" class="regular-text" type="url" name="<?php echo esc_attr( self::OPT ); ?>[service_url]" value="<?php echo esc_attr( $o['service_url'] ); ?>" placeholder="https://dvd.example.com">
						<p class="description">HTTPS address of the server running the playback service.</p></td>
					</tr>
					<tr>
						<th><label for="dvdiso_secret">Shared secret</label></th>
						<td><input id="dvdiso_secret" class="regular-text" type="password" autocomplete="off" name="<?php echo esc_attr( self::OPT ); ?>[secret]" value="<?php echo esc_attr( $o['secret'] ); ?>">
						<p class="description">Must match <code>DVD_SECRET</code> on the playback server. Use 32+ random characters.</p></td>
					</tr>
					<tr>
						<th>Access</th>
						<td><label><input type="checkbox" name="<?php echo esc_attr( self::OPT ); ?>[require_login]" value="1" <?php checked( $o['require_login'], 1 ); ?>> Only logged-in users can start playback</label></td>
					</tr>
					<tr>
						<th><label for="dvdiso_ttl">Token lifetime (seconds)</label></th>
						<td><input id="dvdiso_ttl" type="number" min="30" max="600" name="<?php echo esc_attr( self::OPT ); ?>[token_ttl]" value="<?php echo esc_attr( $o['token_ttl'] ); ?>"></td>
					</tr>
				</table>
				<?php submit_button(); ?>
			</form>
			<p>Usage: <code>[dvd_player src="https://files.example.com/disc.iso" title="My disc"]</code>. The ISO's host must also be listed in <code>DVD_ALLOWED_HOSTS</code> on the server.</p>
		</div>
		<?php
	}

	/* ---------- Signing ---------- */

	private static function src_sig( $src ) {
		return hash_hmac( 'sha256', $src, wp_salt( 'auth' ) );
	}

	private static function b64url( $s ) {
		return rtrim( strtr( base64_encode( $s ), '+/', '-_' ), '=' );
	}

	private static function mint_token( $src ) {
		$o       = self::opts();
		$payload = self::b64url(
			wp_json_encode(
				[
					'src' => $src,
					'exp' => time() + (int) $o['token_ttl'],
					'jti' => wp_generate_uuid4(),
				]
			)
		);
		return $payload . '.' . hash_hmac( 'sha256', $payload, $o['secret'] );
	}

	/* ---------- REST ---------- */

	public static function register_routes() {
		register_rest_route(
			'dvdplayer/v1',
			'/session',
			[
				'methods'             => 'POST',
				'callback'            => [ __CLASS__, 'create_session' ],
				'permission_callback' => [ __CLASS__, 'can_start' ],
				'args'                => [
					'src' => [ 'required' => true, 'type' => 'string' ],
					'sig' => [ 'required' => true, 'type' => 'string' ],
				],
			]
		);
	}

	public static function can_start() {
		$o = self::opts();
		return ! $o['require_login'] || is_user_logged_in();
	}

	public static function create_session( WP_REST_Request $req ) {
		$o = self::opts();
		if ( ! $o['service_url'] || ! $o['secret'] ) {
			return new WP_Error( 'dvdiso_config', 'Player is not configured.', [ 'status' => 500 ] );
		}

		// Basic per-IP rate limit: 10 starts per minute.
		$ip  = isset( $_SERVER['REMOTE_ADDR'] ) ? sanitize_text_field( wp_unslash( $_SERVER['REMOTE_ADDR'] ) ) : 'x';
		$key = 'dvdiso_rl_' . md5( $ip );
		$n   = (int) get_transient( $key );
		if ( $n >= 10 ) {
			return new WP_Error( 'dvdiso_rate', 'Too many requests. Try again in a minute.', [ 'status' => 429 ] );
		}
		set_transient( $key, $n + 1, MINUTE_IN_SECONDS );

		$src = esc_url_raw( (string) $req['src'], [ 'https' ] );
		if ( ! $src || ! hash_equals( self::src_sig( $src ), (string) $req['sig'] ) ) {
			return new WP_Error( 'dvdiso_src', 'Unknown disc source.', [ 'status' => 403 ] );
		}

		return [
			'token'   => self::mint_token( $src ),
			'service' => $o['service_url'],
		];
	}

	/* ---------- Front end ---------- */

	public static function register_assets() {
		$url = plugin_dir_url( __FILE__ ) . 'assets/';
		wp_register_style( 'dvdiso-player', $url . 'player.css', [], self::VER );
		wp_register_script( 'dvdiso-player', $url . 'player.js', [], self::VER, true );
	}

	public static function shortcode( $atts ) {
		$a   = shortcode_atts( [ 'src' => '', 'title' => 'DVD' ], $atts, 'dvd_player' );
		$src = esc_url_raw( $a['src'], [ 'https' ] );
		$o   = self::opts();

		if ( ! $src ) {
			return '<p>DVD player: a valid https "src" is required.</p>';
		}
		if ( ! $o['service_url'] || ! $o['secret'] ) {
			return current_user_can( 'manage_options' ) ? '<p>DVD player: finish setup under Settings → DVD ISO Player.</p>' : '';
		}

		wp_enqueue_style( 'dvdiso-player' );
		wp_enqueue_script( 'dvdiso-player' );
		if ( ! self::$localized ) {
			wp_localize_script(
				'dvdiso-player',
				'DVDISO',
				[
					'rest'  => esc_url_raw( rest_url( 'dvdplayer/v1/session' ) ),
					'nonce' => is_user_logged_in() ? wp_create_nonce( 'wp_rest' ) : '',
				]
			);
			self::$localized = true;
		}

		ob_start();
		?>
		<div class="dvdiso" data-src="<?php echo esc_attr( $src ); ?>" data-sig="<?php echo esc_attr( self::src_sig( $src ) ); ?>" tabindex="0" aria-label="<?php echo esc_attr( $a['title'] ); ?>">
			<div class="dvdiso__stage">
				<video playsinline autoplay></video>
				<div class="dvdiso__overlay">
					<p class="dvdiso__title"><?php echo esc_html( $a['title'] ); ?></p>
					<button type="button" class="dvdiso__start">Play disc</button>
					<p class="dvdiso__status" role="status" aria-live="polite"></p>
				</div>
			</div>
			<div class="dvdiso__remote" hidden>
				<div class="dvdiso__dpad">
					<button type="button" data-cmd="up" aria-label="Up">▲</button>
					<button type="button" data-cmd="left" aria-label="Left">◀</button>
					<button type="button" data-cmd="select" class="dvdiso__ok">OK</button>
					<button type="button" data-cmd="right" aria-label="Right">▶</button>
					<button type="button" data-cmd="down" aria-label="Down">▼</button>
				</div>
				<div class="dvdiso__keys">
					<button type="button" data-cmd="menu">Menu</button>
					<button type="button" data-cmd="back">Back</button>
					<button type="button" data-cmd="prevchapter" aria-label="Previous chapter">⏮</button>
					<button type="button" data-cmd="pause" aria-label="Pause or resume">⏯</button>
					<button type="button" data-cmd="next" aria-label="Next chapter">⏭</button>
					<button type="button" data-cmd="audio">Audio</button>
					<button type="button" data-cmd="sub">Subtitles</button>
					<button type="button" data-act="fullscreen">Fullscreen</button>
					<button type="button" data-act="stop">Eject</button>
				</div>
			</div>
		</div>
		<?php
		return ob_get_clean();
	}
}

DVDISO_Player::init();
