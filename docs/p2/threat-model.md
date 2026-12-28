# Threat model of Person 2's part

What someone could try with the AI, what stops them, and which test shows it. Reviewed by the AI agent that wrote the guard. **An
independent review by a person is still needed before launch.** The rest of the platform is in [Person 1's threat model](../p1/threat-model.md).

Injection cannot be prevented with certainty. So the design assumes that a model can be fooled, and limits what that achieves: it has no
tools, no network, no secrets and no database access, and a person decides about each suggestion.

| Someone tries to | What stops it | Test |
| --- | --- | --- |
| Put instructions for the model into a README, a comment or an answer | The text is sent apart from our instructions, between markers with a random code for each request | `test_answer_and_request`, `test_every_call_has_its_own_code` |
| End the data block early and continue as us | The code cannot be guessed, and look-alike markers are broken up, also in labels | `test_text_cannot_close_its_own_block`, `test_labels_cannot_open_or_close_a_block` |
| Hide instructions in characters nobody sees | Zero-width, bidi, tag and control characters are removed | `test_invisible_characters_do_not_reach_the_model` |
| Make a fooled model change something | It can only return data of a fixed shape. Proposals without a real source, or with signs of injection, are dropped. The developer accepts the rest | `test_an_unfounded_or_invalid_proposal_is_dropped`, `test_unsupported_model_facts_are_dropped` |
| Ask the developer for a password through the model | Such questions are dropped, and no model question can hold up a submission | `test_model_questions_are_limited_optional_and_never_ask_for_secrets` |
| Get secrets out of a repository through the provider | Keys, tokens, passwords, emails and phone numbers are removed before a request and before indexing. Of a settings file only the names are used | `test_secrets_are_removed`, `test_known_token_formats_are_removed`, `test_environment_names_never_come_with_values`, `test_secrets_are_neither_stored_nor_sent` |
| Find prompts or code in logs | Records hold cost, model and outcome. Errors never quote a provider | `test_errors_never_quote_the_provider`, `test_every_request_is_recorded` |
| Have a project analysed that its owner has not released to AI | Person 1's API gives the text only while `ai_allowed` is on. Files need a passed scan | `test_without_permission_nothing_is_sent_to_a_model`, `test_text_of_a_file_without_a_passed_scan_is_never_read` |
| Run up the bill | A daily budget, a limit of requests per minute, 20 analyses a day for each project, and limits on text and answers | `test_budget`, `test_rate_limit`, `test_material_is_limited_redacted_and_ordered` |
| Make us open an address in our network through a link | Nothing here opens a link from a project, an answer or a model. Requests go only to configured services and do not follow redirects. No model gets a tool that opens links | Open: no test. By review of `providers.py` and `core_client.py` |
| Have the platform promise safety, compatibility, rights or speed | Such proposals are dropped. A compatibility verdict comes from rules and tests, never from the model | `test_promises_are_found`, `test_verdict`, `test_the_template_replaces_an_unusable_text` |
| Read another project through a question | The search filters by project in SQL, and only public pages are indexed. A project that is no longer public is removed | `test_answers_stay_inside_one_project`, `test_filters`, `test_events_follow_the_catalogue_and_rebuild_agrees` |
| Make up an answer or its source | An answer without a passage that we supplied is dropped | `test_an_answer_without_a_real_source_is_dropped` |
| Call the AI service from outside | Every route needs the service key | `test_every_route_needs_the_service_key` |
| Block the service with text that is slow to read | Unbroken runs are cut and patterns are bounded in the guard, parsers and compatibility rules. Other patterns: see below | `test_long_hostile_text_takes_no_long_time`, `test_hostile_text_is_not_slow` |

## Private code and Gemini

With Gemini's free tier Google uses the content to improve its products; with the paid tier it does not
([pricing](https://ai.google.dev/gemini-api/docs/pricing), read on 2026-12-28). People may read what is sent to the unpaid service, and
Google asks not to send it anything confidential. Paid requests are still logged for a limited time to detect abuse
([terms](https://ai.google.dev/gemini-api/terms)). **So real projects need a key with billing turned on.** A key does not show its tier, so the code cannot check this.

## What stays open

| Risk | Level | Owner |
| --- | --- | --- |
| Nothing detects a free key in production, so private code could be used by Google | High | Person 4: a paid key. Founders: say in the terms which provider reads the code |
| A second provider for text gets the same private text under its own terms | High if one is configured | Founders: check its terms first |
| A secret in an unknown format, without a telling name, or spread over several lines is not recognised | Medium | Person 2; Person 3's secret scan is the first barrier |
| Signs of injection and promises are found by English phrases. Other words and languages get through | Medium | The developer and the reviewer read every suggestion |
| An answer can repeat a promise that the seller's own page makes | Medium | Person 2: name the seller as the source where answers are shown |
| All projects share one daily budget, so heavy use of one part stops the others. Questions have no limit per person here | Medium | Whoever calls `/answers` must limit it |
| A request that timed out may be billed but counts as free, so the budget can be exceeded | Medium | Person 4: also set a spending limit at the provider |
| The defence against injection is measured only with synthetic cases, and has to be repeated for each model | Medium | Person 2: `ai-intelligence evaluate injection` |
