import os

from aws_cdk import (
    Stack, RemovalPolicy, Duration, CfnOutput, Size,
    aws_s3 as s3,
    aws_dynamodb as ddb,
    aws_cognito as cognito,
    aws_lambda as lambda_,
    aws_s3_notifications as s3n,
    aws_apigatewayv2 as apigw,
    aws_apigatewayv2_integrations as integrations,
    aws_apigatewayv2_authorizers as authorizers,
    aws_cloudfront as cf,
    aws_cloudfront_origins as origins,
    aws_ecr as ecr,
    aws_s3_deployment as s3deploy,
    aws_certificatemanager as acm,
)
from constructs import Construct


class SlidecastStack(Stack):
    def __init__(self, scope: Construct, cid: str, **kwargs):
        super().__init__(scope, cid, **kwargs)

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        shared_layer_path = os.path.join(repo_root, "shared_layer")
        api_asset_path = os.path.join(repo_root, "lambdas", "api")
        thumb_asset_path = os.path.join(repo_root, "lambdas", "thumbnail")

        bucket = s3.Bucket(
            self, "AssetsBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            # Browser presigned PUT uploads originate from the SPA served
            # off CloudFront. The CloudFront domain isn't known at synth
            # time, and this is a personal-scale tool, so we allow the
            # needed methods from any origin. Tighten to the specific
            # CloudFront hostname post-deploy if desired.
            cors=[s3.CorsRule(
                allowed_methods=[
                    s3.HttpMethods.PUT,
                    s3.HttpMethods.GET,
                    s3.HttpMethods.HEAD,
                ],
                allowed_origins=["*"],
                allowed_headers=["*"],
                max_age=3000,
            )],
        )

        table = ddb.Table(
            self, "SlideDecks",
            table_name="SlideDecks",
            partition_key=ddb.Attribute(name="deckId", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        table.add_global_secondary_index(
            index_name="byUpdatedAt",
            partition_key=ddb.Attribute(name="status", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="updatedAt", type=ddb.AttributeType.STRING),
        )
        # Sparse GSI on the human-friendly alias. Only decks that set
        # the `alias` attribute are projected into the index, which is
        # what makes /api/resolve/{alias} a cheap point-lookup.
        table.add_global_secondary_index(
            index_name="byAlias",
            partition_key=ddb.Attribute(name="alias", type=ddb.AttributeType.STRING),
        )

        user_pool = cognito.UserPool(
            self, "UserPool",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            removal_policy=RemovalPolicy.RETAIN,
        )
        # Callback/logout URLs are placeholders at synth time. Cognito
        # requires at least one when the authorization-code grant is
        # enabled, but the real CloudFront domain isn't known until after
        # deploy. scripts/deploy-viewer.sh overrides these with the real
        # https://<DistributionDomain>/ URLs post-deploy — that script is
        # the source of truth for the deployed values.
        user_pool_client = user_pool.add_client(
            "WebClient",
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL],
                callback_urls=["https://localhost:5173/"],
                logout_urls=["https://localhost:5173/"],
            ),
            generate_secret=False,
        )

        # Hosted UI domain. Prefix must be globally unique per region; account id
        # is used to keep it stable across redeploys. Callback URLs for the client
        # are intentionally left unset here because the CloudFront domain is not
        # known at synth time; configure them post-deploy via the AWS console or
        # a follow-up script once DistributionDomain is available.
        user_pool_domain = user_pool.add_domain(
            "HostedUiDomain",
            cognito_domain=cognito.CognitoDomainOptions(
                domain_prefix=f"slidecast-{self.account}",
            ),
        )

        shared_layer = lambda_.LayerVersion(
            self, "SharedLayer",
            code=lambda_.Code.from_asset(shared_layer_path),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
        )

        api_fn = lambda_.Function(
            self, "ApiFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset(api_asset_path),
            layers=[shared_layer],
            timeout=Duration.seconds(15),
            environment={"TABLE_NAME": table.table_name, "BUCKET_NAME": bucket.bucket_name},
        )
        table.grant_read_write_data(api_fn)
        bucket.grant_read_write(api_fn)

        # Thumbnail Lambda ships as a container image because it needs a
        # bundled headless Chromium (Playwright), which is too large for a
        # zip Lambda + layer. See lambdas/thumbnail/Dockerfile. deploy.sh
        # copies shared/deck_model.py and lambdas/api/ddb.py into the
        # build context so the Dockerfile can COPY them.
        # Optional escape hatch for hosts without Docker: reuse an image that a
        # previous deploy already published to the CDK assets ECR repository
        # instead of rebuilding it. Set both variables to the repository name
        # and the image tag shown in the Lambda console (Image URI). Leave
        # them unset for the normal build-from-source path.
        thumb_image_repo = os.environ.get("SLIDECAST_THUMB_IMAGE_REPO")
        thumb_image_tag = os.environ.get("SLIDECAST_THUMB_IMAGE_TAG")
        if thumb_image_repo and thumb_image_tag:
            thumb_code = lambda_.DockerImageCode.from_ecr(
                ecr.Repository.from_repository_name(self, "ThumbImageRepo", thumb_image_repo),
                tag_or_digest=thumb_image_tag,
            )
        else:
            thumb_code = lambda_.DockerImageCode.from_image_asset(thumb_asset_path)

        thumb_fn = lambda_.DockerImageFunction(
            self, "ThumbFn",
            code=thumb_code,
            memory_size=3008,
            # 120s was exceeded by long decks: capture waits for entry
            # animations (~2s/slide), so a 28-slide deck needs ~2.5 min
            # for thumbnail + full PDF. S3-event async invoke, so a
            # generous ceiling costs nothing when unused.
            timeout=Duration.seconds(300),
            ephemeral_storage_size=Size.mebibytes(2048),
            environment={"TABLE_NAME": table.table_name, "BUCKET_NAME": bucket.bucket_name},
        )
        # Least privilege: this function executes untrusted deck HTML in
        # Chromium (sandbox disabled inside the Lambda container), so a
        # renderer escape must not translate into full store access. It
        # only ever reads uploaded decks and writes derived artifacts,
        # plus per-version metadata updates on the deck item.
        bucket.grant_read(thumb_fn, "slides/*")
        # Put + Delete on derived-artifact prefixes only: Delete exists so
        # the renderer can compensate-remove an artifact it wrote after a
        # concurrent hard delete swept the prefixes. Never on slides/*.
        bucket.grant_put(thumb_fn, "thumbnails/*")
        bucket.grant_put(thumb_fn, "pdfs/*")
        bucket.grant_delete(thumb_fn, "thumbnails/*")
        bucket.grant_delete(thumb_fn, "pdfs/*")
        table.grant(thumb_fn, "dynamodb:GetItem", "dynamodb:UpdateItem")
        bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3n.LambdaDestination(thumb_fn),
            s3.NotificationKeyFilter(prefix="slides/", suffix="index.html"),
        )

        authorizer = authorizers.HttpJwtAuthorizer(
            "JwtAuthorizer",
            jwt_issuer=f"https://cognito-idp.{self.region}.amazonaws.com/{user_pool.user_pool_id}",
            identity_source=["$request.header.Authorization"],
            jwt_audience=[user_pool_client.user_pool_client_id],
        )
        http_api = apigw.HttpApi(self, "HttpApi", default_authorizer=authorizer)
        api_integration = integrations.HttpLambdaIntegration("ApiInt", api_fn)
        # Register explicit routes so API Gateway populates pathParameters
        # with the `id` key. A single {proxy+} catch-all would only ever
        # expose pathParameters["proxy"], causing every per-deck route to
        # 404 in the handler.
        for route_path in (
            "/api/decks",
            "/api/decks/{id}",
            "/api/decks/{id}/current",
            "/api/decks/{id}/restore",
            "/api/decks/{id}/share",
            "/api/decks/{id}/share/republish",
            "/api/decks/{id}/download",
        ):
            http_api.add_routes(
                path=route_path,
                methods=[apigw.HttpMethod.ANY],
                integration=api_integration,
            )

        # Play route is GET-only: registering it under ANY would let a
        # wrong-method call fall through to the generic PUT (mint version)
        # or DELETE (archive/hard-delete) deck branches in the handler.
        http_api.add_routes(
            path="/api/decks/{id}/play",
            methods=[apigw.HttpMethod.GET],
            integration=api_integration,
        )

        # Views routes are GET-only. Restrict methods so DELETE/PUT do not
        # fall through to the generic deck handlers (which would archive the
        # deck or mint a pending version).
        for route_path in (
            "/api/decks/{id}/views",
            "/api/decks/{id}/views/export",
        ):
            http_api.add_routes(
                path=route_path,
                methods=[apigw.HttpMethod.GET],
                integration=api_integration,
            )

        # v2: groups, per-deck group/alias binding, and public alias resolve.
        # Each route gets a unique HttpLambdaIntegration id (CDK requires it)
        # but all point to the same api_fn under the same JWT authorizer.
        for rk in (
            "/api/groups",
            "/api/groups/{groupId}",
            "/api/decks/{id}/group",
            "/api/decks/{id}/alias",
            "/api/resolve/{alias}",
        ):
            int_id = "Int" + rk.replace("/", "_").replace("{", "").replace("}", "")
            http_api.add_routes(
                path=rk,
                methods=[apigw.HttpMethod.ANY],
                integration=integrations.HttpLambdaIntegration(int_id, api_fn),
            )

        # Public unauthenticated route for shared/downloaded deck access by
        # opaque token. Overrides the HttpApi's default JWT authorizer with
        # HttpNoneAuthorizer so anonymous viewers can resolve the token.
        http_api.add_routes(
            path="/api/public/{token}",
            methods=[apigw.HttpMethod.GET],
            integration=integrations.HttpLambdaIntegration("IntApiPublic", api_fn),
            authorizer=apigw.HttpNoneAuthorizer(),
        )

        oac = cf.S3OriginAccessControl(self, "Oac")
        s3_origin = origins.S3BucketOrigin.with_origin_access_control(bucket, origin_access_control=oac)
        api_domain = f"{http_api.api_id}.execute-api.{self.region}.amazonaws.com"

        # SPA rewrite via CloudFront Function on the default (S3) behavior
        # only. Distribution-level error_responses cannot be used because
        # they are distribution-wide and would remap real API 404/403
        # responses on the /api/* behavior into index.html+200, masking
        # legitimate API errors. Rewriting extension-less non-/api paths to
        # /index.html at the viewer-request stage keeps SPA deep-links
        # working while /api/* (a separate behavior) is untouched.
        spa_rewrite_fn = cf.Function(
            self, "SpaRewriteFn",
            code=cf.FunctionCode.from_inline(
                "function handler(event) {\n"
                "  var req = event.request;\n"
                "  var uri = req.uri;\n"
                "  // Never rewrite API calls (separate behavior, but guard anyway)\n"
                "  if (uri.startsWith('/api/')) { return req; }\n"
                "  // Private data prefixes are NOT served through CloudFront.\n"
                "  // Decks/thumbnails/PDFs reach clients only via short-lived\n"
                "  // presigned URLs minted by the JWT-protected API; letting\n"
                "  // these paths through would bypass login for anyone who\n"
                "  // can guess a deckId + monotonically increasing version.\n"
                "  // Public share snapshots live under /public/ by design.\n"
                "  if (uri.startsWith('/slides/') || uri.startsWith('/thumbnails/')\n"
                "      || uri.startsWith('/pdfs/')) {\n"
                "    return { statusCode: 403, statusDescription: 'Forbidden' };\n"
                "  }\n"
                "  // Serve real files (anything with an extension) as-is\n"
                "  var last = uri.split('/').pop();\n"
                "  if (last.indexOf('.') !== -1) { return req; }\n"
                "  // SPA client-side route -> index.html\n"
                "  req.uri = '/index.html';\n"
                "  return req;\n"
                "}"
            ),
            runtime=cf.FunctionRuntime.JS_2_0,
        )

        # Optional SSO gate in front of the whole site (viewer and API).
        #
        # When SLIDECAST_SSO_GATE_DIR and SLIDECAST_SSO_KEY_GROUP_ID are set,
        # every behavior requires CloudFront signed cookies issued by an
        # external signer that authenticates the viewer first. Requests
        # without a valid cookie get a 403, which CloudFront answers with
        # /error/403.html from the gate directory; that page loads a small
        # script from /js/ (served without the cookie requirement) that sends
        # the browser to the signer and back. The gate directory must contain
        # exactly `error/403.html` and `js/<handler>.js`; it is deployed into
        # the assets bucket without pruning so uploaded decks are untouched.
        #
        # The key pair, key group and the signer-side secret are provisioned
        # outside this stack (they hold private key material), so only the
        # key group id is referenced here. Leave both variables unset for an
        # open deployment that relies on Cognito alone.
        gate_dir = os.environ.get("SLIDECAST_SSO_GATE_DIR")
        gate_key_group_id = os.environ.get("SLIDECAST_SSO_KEY_GROUP_ID")
        sso_gate = bool(gate_dir and gate_key_group_id)
        trusted_key_groups = None
        if sso_gate:
            trusted_key_groups = [
                cf.KeyGroup.from_key_group_id(self, "SsoGateKeyGroup", gate_key_group_id)
            ]

        # Optional custom domain. The ACM certificate must live in us-east-1
        # and already cover the domain; the DNS record pointing the domain at
        # the distribution is managed outside this stack. Keeping the alias
        # here (instead of adding it in the console) means a redeploy cannot
        # silently drop it.
        custom_domain = os.environ.get("SLIDECAST_DOMAIN_NAME")
        custom_cert_arn = os.environ.get("SLIDECAST_CERTIFICATE_ARN")
        use_custom_domain = bool(custom_domain and custom_cert_arn)

        distribution = cf.Distribution(
            self, "Cdn",
            default_root_object="index.html",
            domain_names=[custom_domain] if use_custom_domain else None,
            certificate=acm.Certificate.from_certificate_arn(self, "SiteCert", custom_cert_arn)
            if use_custom_domain else None,
            default_behavior=cf.BehaviorOptions(
                origin=s3_origin,
                viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                trusted_key_groups=trusted_key_groups,
                function_associations=[cf.FunctionAssociation(
                    function=spa_rewrite_fn,
                    event_type=cf.FunctionEventType.VIEWER_REQUEST,
                )],
            ),
            additional_behaviors={
                "/api/*": cf.BehaviorOptions(
                    origin=origins.HttpOrigin(api_domain),
                    viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cf.AllowedMethods.ALLOW_ALL,
                    cache_policy=cf.CachePolicy.CACHING_DISABLED,
                    origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    trusted_key_groups=trusted_key_groups,
                ),
            },
            # Distribution-wide 403 remap is acceptable here (unlike a 404
            # remap, see SpaRewriteFn above): the API never emits 403 itself
            # (JWT failures are 401), so a 403 always means "no signed cookie".
            error_responses=[cf.ErrorResponse(
                http_status=403,
                response_http_status=403,
                response_page_path="/error/403.html",
                ttl=Duration.seconds(0),
            )] if sso_gate else None,
        )

        if sso_gate:
            gate_js_dir = os.path.join(gate_dir, "js")
            for script in sorted(os.listdir(gate_js_dir)):
                # The redirect script must load before the viewer has a cookie.
                distribution.add_behavior(
                    f"/js/{script}", s3_origin,
                    viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    cache_policy=cf.CachePolicy.CACHING_OPTIMIZED,
                )
            s3deploy.BucketDeployment(
                self, "SsoGateAssets",
                sources=[s3deploy.Source.asset(gate_dir)],
                destination_bucket=bucket,
                prune=False,
                distribution=distribution,
                distribution_paths=["/error/*", "/js/*"],
            )

        # Public share viewer. With the SSO gate on, share links on the main
        # domain require the gate's login, so shared decks get a second,
        # deliberately unauthenticated distribution that exposes only the
        # public surface: the /p/{token} viewer route, its bundle, the
        # published snapshots under /public/, and the token lookup API.
        # Everything else (gallery, login, private prefixes, the rest of the
        # API) is refused at the edge before reaching any origin. Share links
        # are minted against this domain by the viewer (VITE_PUBLIC_SHARE_ORIGIN,
        # see scripts/deploy-viewer.sh); existing tokens keep working on both
        # domains because the token space is shared.
        public_share = sso_gate and os.environ.get("SLIDECAST_PUBLIC_SHARE_DIST", "1") != "0"
        if public_share:
            public_share_fn = cf.Function(
                self, "PublicShareGateFn",
                code=cf.FunctionCode.from_inline(
                    "function handler(event) {\n"
                    "  var req = event.request;\n"
                    "  var uri = req.uri;\n"
                    "  // Published snapshots and the viewer bundle are the only files served.\n"
                    "  if (uri.startsWith('/public/') || uri.startsWith('/assets/')) { return req; }\n"
                    "  if (uri === '/favicon.svg' || uri === '/favicon-32.png' || uri === '/apple-touch-icon.png') { return req; }\n"
                    "  // The public viewer route is a client-side route of the SPA.\n"
                    "  if (uri === '/p' || uri.startsWith('/p/')) { req.uri = '/index.html'; return req; }\n"
                    "  // Gallery, login, private prefixes and anything else: refused at the edge.\n"
                    "  return { statusCode: 403, statusDescription: 'Forbidden' };\n"
                    "}"
                ),
                runtime=cf.FunctionRuntime.JS_2_0,
            )
            public_share_dist = cf.Distribution(
                self, "PublicShareCdn",
                comment="Slidecast public share viewer (unauthenticated by design)",
                default_behavior=cf.BehaviorOptions(
                    origin=origins.S3BucketOrigin.with_origin_access_control(
                        bucket, origin_access_control=oac,
                    ),
                    viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    function_associations=[cf.FunctionAssociation(
                        function=public_share_fn,
                        event_type=cf.FunctionEventType.VIEWER_REQUEST,
                    )],
                ),
                additional_behaviors={
                    "/api/public/*": cf.BehaviorOptions(
                        origin=origins.HttpOrigin(api_domain),
                        viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                        allowed_methods=cf.AllowedMethods.ALLOW_GET_HEAD_OPTIONS,
                        cache_policy=cf.CachePolicy.CACHING_DISABLED,
                        origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    ),
                },
            )
            CfnOutput(self, "PublicShareDomain", value=public_share_dist.distribution_domain_name)
            CfnOutput(self, "PublicShareDistributionId", value=public_share_dist.distribution_id)

        CfnOutput(self, "DistributionDomain", value=distribution.distribution_domain_name)
        CfnOutput(self, "DistributionId", value=distribution.distribution_id)
        CfnOutput(self, "UserPoolId", value=user_pool.user_pool_id)
        CfnOutput(self, "UserPoolClientId", value=user_pool_client.user_pool_client_id)
        CfnOutput(self, "BucketName", value=bucket.bucket_name)
        CfnOutput(self, "CognitoDomain", value=user_pool_domain.domain_name)
